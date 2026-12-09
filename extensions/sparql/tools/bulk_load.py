"""Loads a set sorted by bulk_sort.py into GreyCat: the bulk load, in seven passes (bulk_api).
Runs in the automation application.

The files are read from SORTED_SET_PREFIX in the Cellar, in this order: terms, dictionary, values, links, incoming links,
then the two indexes: predicates and value keys. After the last pass, the loader declares the indexes complete
(bulk_api::bulk_finish): searches by predicate alone or by value alone then go through them.
Each file is cut into slices of CHUNK_LINES lines. A slice is uploaded to GreyCat (PUT /files), then written by a background
task of class TASK_CLASS (large by default): one slice, one transaction.
The graph TARGET_GRAPH is created if it does not exist; DISTRICT_SIZE sets the size of its districts at creation.

In results/<TARGET_NAME>/ in the Cellar, bulk_load_<TARGET_GRAPH>.csv keeps one line per slice written, with its
duration: the loader log. It is read again at start-up, to carry on the slice numbers.
GreyCat, not the log, says where each pass resumes: bulk_api::bulk_progress says how many lines of each pass the graph
holds, and GreyCat refuses a slice that is not the next one. Two loaders started by mistake on the same graph, or a
slice sent again after a cut, therefore write nothing twice. When the log says otherwise, the loader says so and
resumes where GreyCat says.
With LOAD_WORDS=1, the word index is loaded after the other passes, from words.gz (bulk_api::bulk_words): on a graph that
is already loaded, only this pass runs.
With RELOAD_WORDS=1, the word index is emptied then reloaded from words.gz, for a graph whose word index was split
differently from the sorted set's words.gz (the loader reports "word index splitting: index built with …"):
RELOAD_WORDS therefore also asks for the word pass, with or without LOAD_WORDS=1.
With RELOAD_VALUE_KEYS=1, the value index is emptied then rebuilt from keys.gz (bulk_api::bulk_value_keys).
In both cases, GreyCat says whether the reload is already under way, or whether the index is already built this way:
it is then not emptied again. A RELOAD_ setting left in place therefore does not empty the index at every launch.
The object sets (the distinct resource objects of each predicate, bulk_api::bulk_objects) are loaded from objects.gz
after the other passes, by default when the manifest counts them (a set sorted with them), or with LOAD_OBJECTS=1, which
stops the loader if it does not; LOAD_OBJECTS=0 leaves them out. On a graph that is already loaded, only this pass runs.
With RELOAD_OBJECTS=1, the sets are emptied then reloaded from objects.gz, unless their reload is under way: the sets
left stale by removals one by one are made again. Left in place, it empties and reloads them at every launch, and each
emptying leaves the former sets in the store as dead space.

Nothing is emptied or declared complete without a check, and the checks cover content, not counts:
1. the manifest carries the fingerprint of the content of each sorted file. The loader recomputes it on the file it
   has just downloaded, before using it: a file that is not the one in the manifest (a sort redone in the same place
   and cut halfway) stops it. A manifest without fingerprints is refused: the set is sorted again;
2. the graph is bound to the sorted set by the fingerprint of its data (bulk_api::bulk_stamp). A graph that already
   holds resources and is not bound to this set (bound to nothing or to another set) is bound to it only with a full
   proof: the addresses in terms.gz, the values in values.gz and the links in links.gz, which GreyCat compares with
   its own, slice by slice (bulk_api::bulk_adopt_terms, bulk_adopt_values, bulk_adopt_links, bulk_adopt). This takes
   as long as three load passes, once per graph; an interrupted proof resumes where it stopped;
3. an index is emptied only after that, once its file has been checked, and GreyCat refuses to empty it for another
   sorted set;
4. the number of lines of each pass, read from the manifest, is announced to GreyCat (bulk_api::bulk_expect), along
   with how the index is built: it refuses to declare complete an index that does not have that number of lines;
5. at the end, the graph's counters, the count of each pass and how the two reloadable indexes were built are
   compared with the manifest. The final message says what was compared, and what could not be.

During the load, the graph is held: closed to single writes by a hold with a lease that the loader renews
(bulk_api::bulk_hold, bulk_beat; settings HOLD_LEASE_SECONDS and HEARTBEAT_TIMEOUT_SECONDS). Every call that writes while the graph is held carries
the launch's mark: GreyCat refuses the call of a launch that no longer holds the graph (`SignedClient`,
bulk_api::bulk_held_slice, bulk_held_step, bulk_held_expect, bulk_held_adopt). A loader that has lost its hold can
therefore change nothing more.
"""

import contextlib
import csv
import hashlib
import itertools
import json
import os
import random
import re
import signal
import sys
import threading
import time
import urllib.error
import uuid
from pathlib import Path

import common
import bulk_sort

SLICE_SIZE = common.number(os.environ, "CHUNK_LINES", 4000000, 1, 100_000_000, whole=True)
# the background task class: small, medium or large; empty means large. Any other value stops the loader here.
TASK_CLASS = common.choice(os.environ, "TASK_CLASS", "large", ("small", "medium", "large"))
# The pass names and file names are persisted: the pass names in the loader log, the file names in the Cellar.
PASSES = (("terms", "terms.gz", "bulk_api::bulk_terms"),
          ("dictionary", "dictionary.gz", "bulk_api::bulk_dictionary"), ("values", "values.gz", "bulk_api::bulk_values"),
          ("links", "links.gz", "bulk_api::bulk_links"), ("incoming", "incoming.gz", "bulk_api::bulk_incoming"),
          ("predicates", "predicates.gz", "bulk_api::bulk_predicates"), ("keys", "keys.gz", "bulk_api::bulk_value_keys"))
# the word index pass, kept apart: requested by LOAD_WORDS=1, after the others
WORDS_PASS = ("words", "words.gz", "bulk_api::bulk_words")
# the object sets pass, kept apart too: after the word index (LOAD_OBJECTS)
OBJECTS_PASS = ("objects", "objects.gz", "bulk_api::bulk_objects")
# the columns of the loader log (persisted in the Cellar)
FIELDS = ["pass", "slice", "lines", "seconds", "timestamp", "note"]
# A tracking line in the log: it counts no lines, and its note says that a pass resumes or starts again.
TRACKING = "tracking"
# The timeout of a heartbeat, in seconds: past it, the heartbeat is dropped and the next one will go through.
BEAT_WAIT = common.number(os.environ, "HEARTBEAT_TIMEOUT_SECONDS", 30, 1, 300, whole=True)
# The lease of the graph's hold, in seconds: the silence after which another launch may take the hold over.
# Its floor is four times the heartbeat timeout (120 s in production). The loader sends a heartbeat every quarter of the
# lease: a heartbeat is then never still waiting when the next one is due, and a lost heartbeat leaves half the lease.
# A shorter lease would be eaten by a single slow heartbeat, and the loader would lose its hold while alive.
LEASE = common.number(os.environ, "HOLD_LEASE_SECONDS", 300, 4 * BEAT_WAIT, 86400, whole=True)
# How many times a hold request waits for the end of another launch's lease (`Hold.take`). One wait is usually enough:
# at the next request, the holder's silence exceeds its lease, and GreyCat grants the takeover.
# If GreyCat still refuses after three waits, it is not saying what it is waiting for: the loader stops with a message giving the reason.
TAKE_WAITS = 3
# How many seconds the loader waits for an unresponsive GreyCat to come back, and how many times it resumes.
BACK = common.RECOVERY_WAIT
RESUMES = common.number(os.environ, "RECOVERIES_MAX", 10, 0, 1000, whole=True)
# the name of each pass in the progress that GreyCat keeps (bulk_api::bulk_progress)
PROGRESS = {"terms": "terms", "dictionary": "dictionary", "values": "values", "links": "links", "incoming": "incoming",
            "predicates": "predicates", "keys": "value_keys", "words": "words", "objects": "objects"}
# The fields that bulk_api::bulk_progress always returns (`BulkProgress`, bulk_api.gcl), absent graph included: each
# answer is checked on arrival (`progress_of`), then read without any default value.
PROGRESS_FIELDS = {**{field: int for field in PROGRESS.values()}, "finished": bool, "words_finished": bool,
                   "objects_finished": bool, "stamped": bool, "counted": list, "value_keys_made": int, "words_made": int,
                   "adopting": int, "adopt_terms": int, "adopt_values": int, "adopt_links": int, "adopt_incoming": int,
                   "loaded": bool, "sort": int}


class Stop(Exception):
    """The load cannot go on."""


def progress_of(gc, graph):
    """How far the graph has got, according to GreyCat (bulk_api::bulk_progress). Fail fast: a missing field, or one
    of another type, stops the loader and names it. With a default value (0 or false), a pass would restart from its
    first line, a proof from its beginning, and an index declared complete would be emptied again, silently."""
    return common.fields(gc.call("bulk_api::bulk_progress", [graph], 300), PROGRESS_FIELDS, "bulk_api::bulk_progress", Stop)


def stats_of(gc, graph):
    """The graph's counters (load_api::stats), checked the same way (`common.GRAPH_STATS`)."""
    return common.fields(gc.call("load_api::stats", [graph], 300), common.GRAPH_STATS, "load_api::stats", Stop)


def slices(lines, size):
    """Cuts a sequence of lines into slices of `size` lines; each slice is an iterator, to be read in full."""
    lines = iter(lines)
    for first in lines:
        yield itertools.chain([first], itertools.islice(lines, size - 1))


def done_lines(rows, name):
    """Number of slices and of lines already written for a pass, according to the log."""
    mine = [r for r in rows if r["pass"] == name]
    return len(mine), sum(int(r["lines"]) for r in mine)


def write_slice(path, slice_lines):
    count = 0
    with open(path, "wb") as f:
        for line in slice_lines:
            f.write(line)
            f.write(b"\n")
            count += 1
    return count


def plan(progress, words):
    """The passes to send, according to what GreyCat says about the graph.
    - A load declared finished receives none of the graph's passes any more.
    - A graph whose load was declared finished once only resumes the value index.
    - The word index is a separate pass, sent if it is requested and not already finished."""
    names = [name for name, _, _ in PASSES]
    if progress["finished"]:
        names = []
    elif progress["loaded"]:
        # The load was declared finished once: the graph holds all its addresses, values and links, and only the
        # value index can have been emptied. It alone is reloaded. Resuming every pass would fail: if the graph keeps
        # an address from an undone write, the address pass would find "12 lines instead of 11" and stop the loader,
        # with the index already emptied.
        names = ["keys"]
    if words and not progress["words_finished"]:
        names.append(WORDS_PASS[0])
    return names


def held_lines(progress, name):
    """Number of lines of a pass that GreyCat already holds (answer checked by `progress_of`)."""
    return progress[PROGRESS[name]]


def subject_slices(lines, size):
    """Cuts `subject<TAB>…` lines, ordered by subject, into slices of at least `size` lines that end with their
    subject: a slice never starts in the middle of a subject's lines. As with `slices`, each slice is an iterator, to
    be read in full before the next one."""
    lines = iter(lines)
    pending = [next(lines, None)]

    def one_slice():
        count, last = 0, None
        while pending[0] is not None:
            subject = pending[0].split(b"\t", 1)[0]
            if count >= size and subject != last:
                return
            yield pending[0]
            count, last = count + 1, subject
            pending[0] = next(lines, None)

    while pending[0] is not None:
        yield one_slice()


def first_slice(rows, name, held, size):
    """The number of the next slice of a pass that already holds `held` lines: the number of slices done since the
    pass started from its first line. The last log lines of this pass give it when their counts add up exactly to
    `held`. Otherwise (no log, a slice finished by GreyCat but not logged, the log of another launch), it is computed
    from the slice size."""
    if held <= 0:
        return 0
    count, total = 0, 0
    for row in reversed([r for r in rows if r["pass"] == name]):
        total += int(row["lines"])
        count += 1
        if total >= held or int(row["slice"]) == 0:
            break
    return count if total == held else -(-held // size)


def stamp_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def tracking(record, name, index, note):
    """Writes a tracking line to the log: the pass `name` resumes or starts again at slice `index`."""
    record({"pass": TRACKING, "slice": index, "lines": 0, "seconds": 0, "timestamp": stamp_now(), "note": f"{name}: {note}"})


def load_pass(name, lines, send, rows, record, size=SLICE_SIZE, clock=time.time, held=None, cut=slices):
    """Writes a pass, slice by slice, skipping what is already written.
    `held` is the number of lines that GreyCat holds for this pass: it is the authority. The log `rows` may say less
    (the automation was cut before logging a slice that GreyCat finished) or more (the storage was restored to an
    older state). Without `held`, the log is the fallback.
    `send(slice number, slice, lines already written)` writes a slice and returns its number of lines.
    `record(log line)` logs it. Returns the total number of lines of the pass.
    Slice numbers carry on from one launch to the next: a pass resumed after 4 lines, with slices of 2, writes slice 2,
    and a tracking line records it. A pass that restarts from its first line restarts from slice 0."""
    skip_slices, total = done_lines(rows, name)
    if held is not None:
        total = held
        skip_slices = first_slice(rows, name, held, size)
        if held > 0:
            tracking(record, name, skip_slices, f"resumed at slice {skip_slices}, {held} lines already done in GreyCat")
    lines = itertools.islice(lines, total, None)
    for index, slice_lines in enumerate(cut(lines, size), skip_slices):
        t0 = clock()
        count = send(index, slice_lines, total)
        total += count
        record({"pass": name, "slice": index, "lines": count, "seconds": round(clock() - t0, 1),
                "timestamp": stamp_now(), "note": ""})
    return total


def _forget(gc, remote):
    """Deletes an uploaded file once its task has finished."""
    common.forget_file(gc, remote)


# the name of a graph as it goes into a file name: the same for every tool (common.file_name)
file_name = common.file_name


# how many times a call refused for a conflicting write is sent again before stopping
CONFLICT_RETRIES = 6


def sender(gc, graph, name, fn, work, task_class=TASK_CLASS, token="", extra=(), wait=lambda attempt: time.sleep(0.2 * attempt),
           before=None):
    """Uploads a slice to GreyCat, has a background task write it, then deletes the file.
    Each slice goes with the number of lines of its pass already written: GreyCat refuses a slice that is not the
    next one. `token` makes the name of the uploaded file unique to this loader: two loaders started by mistake on the
    same graph do not overwrite each other's files."""
    check = before

    def send(index, slice_lines, before):
        if check is not None:
            check()  # does this launch still hold the graph? (`Hold.check`)
        suffix = f"_{token}" if token else ""
        local, remote = Path(work) / f"slice_{file_name(graph)}_{name}{suffix}", f"import/{file_name(graph)}_{name}{suffix}"
        try:
            count = write_slice(local, slice_lines)
            with open(local, "rb") as f:
                path = gc.put_file(remote, f, size=local.stat().st_size)
        finally:
            local.unlink(missing_ok=True)
        try:
            for attempt in range(1, CONFLICT_RETRIES + 1):
                try:
                    result = gc.call_task(fn, [graph, path, before, *extra], task_class)
                    break
                except common.TaskError as e:
                    # A SPARQL write finished while the slice was running: GreyCat refuses the whole slice (two
                    # overlapping transactions, see Graph.note_edit). Nothing is written: it is sent again.
                    if not common.conflicting(str(e)) or attempt == CONFLICT_RETRIES:
                        raise
                    wait(attempt)
        except common.TaskLate as e:
            # The task is still running in GreyCat: its file is not deleted from under it, and the loader stops.
            # Started again too early, it would send the same slice alongside the running task.
            raise Stop(f"{name}, slice {index}: {e}. The task is still running: wait for it to finish (Explorer, "
                       f"tasks tab) before starting again. The file {remote} is left in place.") from e
        except BaseException:
            _forget(gc, remote)
            raise
        _forget(gc, remote)
        if result["lines"] != count:
            raise Stop(f"{name}, slice {index}: {count} lines sent, {result['lines']} written")
        return count
    return send


def check(stats, manifest, words=False, objects=False):
    """Differences between the graph's counters and the sort manifest; an empty list if everything matches.
    With `words`, the word index must be declared complete too; with `objects`, the object sets.
    A graph may hold more addresses than its set: those of triples added one by one then removed, which no longer
    carry anything. The adoption proof accepts them on that condition (GreyCat checks it); this is not a difference as
    long as the triples, values and links match: otherwise the end would be a false failure."""
    expected = {"resources": manifest["addresses"], "triples": manifest["triples"], "values": manifest["values"],
                "links": manifest["links"], "tidied": manifest["links"], "pending": 0,
                "predicates_indexed": True, "values_indexed": True}
    if words:
        expected["words_indexed"] = True
    if objects:
        expected["objects_indexed"] = True
    if stats["edited"]:
        # The graph has gained or lost triples one by one since it was bound to its set: its counts are no longer those
        # of the manifest, and that is not a load difference. Without this exception, the loader would end in failure
        # on "triples: 19 instead of 18", with a correct and complete index. The lines of each pass are still
        # compared (`comparison`), and the final message says what was not.
        # (`pending` too: a link written since then waits for background tidying)
        for k in ("resources", "triples", "values", "links", "tidied", "pending"):
            del expected[k]
    return [f"{k}: {stats[k]} instead of {v}" for k, v in expected.items()
            if stats[k] != v and not (k == "resources" and stats[k] > v)]


def extra_terms(stats, manifest):
    """How many more addresses the graph holds than its set (left by undone writes)."""
    return max(0, stats["resources"] - int(manifest["addresses"]))


# for each pass that GreyCat counts, the manifest count it must reach
PASS_COUNTS = {"dictionary": "addresses", "values": "values", "links": "links", "incoming": "links",
               "predicates": "predicate_pairs", "value_keys": "keys"}
# the same count, by the loader's name for the pass
MANIFEST_COUNTS = {"terms": "addresses", "dictionary": "addresses", "values": "values", "links": "links",
                   "incoming": "links", "predicates": "predicate_pairs", "keys": "keys", "words": "words",
                   "objects": "objects"}


def counted_passes(words=False, objects=False):
    """The passes GreyCat counts and the manifest count each must reach: those of every load, then the word index and
    the object sets when they are requested."""
    return dict(PASS_COUNTS, **({"words": "words"} if words else {}), **({"objects": "objects"} if objects else {}))


def comparison(progress, manifest, words=False, objects=False):
    """Compares the lines written by each pass, and how the two reloadable indexes were built, with the sort manifest.
    Returns (differences, passes compared, what could not be compared and why): the loader only calls compliant what
    it has compared.
    The graph's counters do not see an index written halfway or twice: the count of each pass does.
    The count does not see an index built with another key or another word splitting, which has the same number of
    lines: GreyCat keeps how each index was built (`value_keys_made`, `words_made`), compared here.
    GreyCat says which passes it keeps a count of (`counted`): a graph written triple by triple keeps none, and only
    the indexes loaded since are compared; what is not compared is said. A count missing from the manifest is not
    compared either."""
    expected = counted_passes(words, objects)
    counted = set(progress["counted"])
    gaps, compared, skipped = [], [], []
    for name, key in expected.items():
        if key not in manifest:
            skipped.append(f"pass {name} (the manifest does not give its count)")
        elif name not in counted:
            skipped.append(f"pass {name} (GreyCat does not keep its count for this graph)")
        else:
            compared.append(name)
            if progress[name] != manifest[key]:
                gaps.append(f"pass {name}: {progress[name]} lines instead of {manifest[key]}")
    wanted = made_of(manifest)
    for name, label, redo in (("value_keys", "value index key", "RELOAD_VALUE_KEYS"),
                              ("words", "word index splitting", "RELOAD_WORDS")):
        if name not in expected:
            continue
        held = progress[f"{name}_made"]
        if held and wanted[name] and held != wanted[name]:
            gaps.append(f"{label}: index built with {held}, the manifest announces {wanted[name]} ({redo}=1 rebuilds it)")
        elif not held:
            skipped.append(f"{label} (GreyCat does not know how this index was built)")
        elif not wanted[name]:
            skipped.append(f"{label} (the manifest does not say)")
        else:
            compared.append(f"{name} ({label})")
    return gaps, compared, skipped


def check_passes(progress, manifest, words=False, objects=False):
    """Differences between the lines written by each pass and the sort manifest; an empty list if nothing differs in
    what could be compared (see `comparison`)."""
    return comparison(progress, manifest, words, objects)[0]


def final_message(seconds, compared, skipped, words, edited=False):
    """The final message: what was compared with the manifest, and what was not. "Compliant with the manifest" is
    reported without reservation only if every pass was compared. `edited`: the graph has gained or lost triples one by
    one since it was bound, so its counters are not compared."""
    done = "graph counters" + (", lines of passes " + ", ".join(compared) if compared else "")
    if edited:
        done = "index state" + (", lines of passes " + ", ".join(compared) if compared else "")
        skipped = list(skipped) + ["the graph counters (it has gained or lost triples one by one since it was bound to its set)"]
    if skipped or not compared:
        text = f"bulk load finished. Compared with the manifest, no difference: {done}. Not compared: " + ", ".join(
            skipped or ["the lines of the passes"])
    else:
        text = f"bulk load finished and compliant with the manifest ({done})"
    if not words:
        text += ". Word index: not requested, not checked"
    return f"{text}. {seconds:.0f} s"


def stamp_of(manifest):
    """The stamp that binds a graph to its sorted set: computed from the content fingerprint of its addresses, values
    and links (bulk_sort.data_of), and from nothing else. Two sorts of the same data give the same stamp. An index or
    the object sets rebuilt with another number of lines (SORT_INDEXES_ONLY, SORT_WORDS_ONLY, SORT_OBJECTS_ONLY) do not
    change it.
    A manifest that does not carry these fingerprints cannot be used: `need_digests` stops it first."""
    return int(hashlib.sha256(manifest["fingerprint"].encode()).hexdigest()[:15], 16)


def need_digests(manifest, files):
    """Stops the loader if the manifest does not carry the fingerprint of its addresses, values and links and of each of
    these files, and the set's fingerprint that follows from them."""
    digests = manifest.get("hashes") or {}
    missing = [name for name in (*bulk_sort.DATA_FILES, *files) if name not in digests]
    if missing or manifest.get("fingerprint") != bulk_sort.data_of(digests):
        raise Stop("the manifest does not carry the content fingerprints of its files"
                   + (f" ({', '.join(missing)})" if missing else "") + ": the set must be sorted again")


def verified(path, name, manifest):
    """Recomputes the content fingerprint of a sorted file and compares it with the manifest's, before using it. A file
    that is not the one the manifest describes stops the loader: nothing from it is sent."""
    lines, digest = bulk_sort.gz_digest(path)
    wanted = (manifest.get("hashes") or {}).get(name)
    if digest != wanted:
        raise Stop(f"{name} is not the file the manifest describes ({lines} lines, fingerprint {digest}, the "
                   f"manifest carries {wanted}): the sorted set has changed since its manifest, nothing is sent")
    return path


def made_of(manifest):
    """How the reloadable indexes were built, according to the manifest: the computation of the value index key, the
    word splitting (0 for a manifest without words.gz), and the ceiling of the object sets (0 without objects.gz),
    which GreyCat compares with its own when the count of the pass is announced."""
    return {"value_keys": int(manifest["value_key"]), "words": int(manifest.get("word_split", 0)),
            "objects": int(manifest.get("objects_max", 0))}


def _to_reset(held, wanted, finished, made, wanted_made, what):
    if not finished and 0 < held and (wanted is None or held <= wanted) and made == wanted_made:
        return False, f"reload already under way ({held} lines written), the index is not emptied again"
    if finished and wanted_made and made == wanted_made and (wanted is None or held == wanted):
        return False, f"{what} already built this way from this sorted set ({held} lines): nothing is emptied, the setting can be removed"
    return True, f"{what} emptied, to be reloaded"


def keys_to_reset(progress, manifest):
    """Must the value index be emptied, when RELOAD_VALUE_KEYS asks for it? Returns (yes or no, the reason).
    The answer comes from GreyCat, not from the log: the log of a previous load already contains the value key pass,
    and the reset would then not happen, silently.
    The index is not emptied if its reload is under way, nor if it is complete and already built with the key the
    manifest announces: RELOAD_VALUE_KEYS left in place does not empty it at every launch.
    A reload under way is resumed only if it was started the same way (`value_keys_made`): otherwise the index would
    mix two computations, so it is emptied."""
    return _to_reset(progress["value_keys"], manifest.get("keys"), progress["finished"],
                     progress["value_keys_made"], made_of(manifest)["value_keys"], "value index")


def words_to_reset(progress, manifest):
    """The same decision for the word index, when RELOAD_WORDS asks for it: an index split differently from the
    sorted set's words.gz is emptied then reloaded from it."""
    return _to_reset(progress["words"], manifest.get("words"), progress["words_finished"],
                     progress["words_made"], made_of(manifest)["words"], "word index")


def objects_to_reset(progress, manifest):
    """Must the object sets be emptied, when RELOAD_OBJECTS asks for it? Returns (yes or no, the reason). They are
    emptied unless their reload is under way: complete, they may hold sets left stale by removals one by one, which
    only a reload makes again."""
    if not progress["objects_finished"] and progress["objects"] > 0:
        return False, f"reload already under way ({progress['objects']} lines written), the object sets are not emptied again"
    return True, "object sets emptied, to be reloaded"


def long_call(gc, fn, args, task_class=TASK_CLASS):
    """A call that may take a while on a large graph, made as a background task. GreyCat cuts any direct call after its
    native timeout (GREYCAT_REQUEST_TTL); it does not cut tasks. The passes
    go that way too (`sender`). The calls that stay direct read or write a few fields of the graph, whatever its
    size."""
    return gc.call_task(fn, args, task_class)


class Restart(Exception):
    """The proof under way is no longer valid: a write has landed since its last slice."""


# The proof pass names are persisted in the loader log.
PROOF = (("terms_proof", "terms.gz", "bulk_api::bulk_adopt_terms", "adopt_terms", slices),
         ("values_proof", "values.gz", "bulk_api::bulk_adopt_values", "adopt_values", None),
         ("links_proof", "links.gz", "bulk_api::bulk_adopt_links", "adopt_links", None),
         ("incoming_proof", "incoming.gz", "bulk_api::bulk_adopt_incoming", "adopt_incoming", None))


def retry_on_conflict(call, tries=CONFLICT_RETRIES, wait=lambda attempt: time.sleep(0.2 * attempt)):
    """A direct call to GreyCat, sent again if it is refused as a conflicting write ("fusion"): nothing was done, so the
    call goes again. Any other error is raised."""
    for attempt in range(1, tries + 1):
        try:
            return call()
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                raise  # not a refusal: GreyCat, or whatever stands in front of it, is not answering (see `steady`)
            whole = said(e)
            if not common.conflicting(whole) or attempt == tries:
                stop = Stop(f"GreyCat refused a call (status {e.code}): {common.plain(whole[:500])}")
                stop.said = whole  # the whole refusal: what a caller reads in it does not depend on the cut
                raise stop from e
            wait(attempt)
        except common.TaskLost:
            raise
        except common.TaskError as e:
            # the same call made as a background task (`long_call`): its refusal arrives through the task state
            if not common.conflicting(str(e)) or attempt == tries:
                raise
            wait(attempt)


def loaded(progress):
    """True for a graph whose load was declared finished once: it holds all its addresses, values and links, and only
    an index can be under way (emptied to be reloaded)."""
    return progress["loaded"]


def prove(gc, graph, progress, stamp, manifest, opener, rows, record, work, size=SLICE_SIZE, task_class=TASK_CLASS, log=print,
          check=None):
    """Proves to GreyCat that a graph which already holds resources does match this sorted set, then binds
    it to the set.
    The addresses in terms.gz, the values in values.gz and then the links in links.gz are sent in slices: GreyCat
    compares each address with the one carrying the same number, and each value and each link with those of the same
    subject. Nothing is sampled at random: a sorted set of barely different data would pass any sample that missed the
    difference.
    A graph whose load was declared finished must hold the whole set: its counts are compared with the manifest before
    anything is sent. A graph whose load is not finished holds the start of the set: the proof covers the first lines
    of each file, as many as the graph holds, incoming links included (they are ordered by object: two sets with the
    same first links do not have the same first incoming links).
    What the proof does not cover is not kept: GreyCat resets the dictionary to its first line and empties the indexes
    that were not declared complete. The loader therefore reads the graph's progress again after the proof.
    An interrupted proof resumes where GreyCat stands. A write landing during the proof cancels it: it restarts from
    the first address, three times at most."""
    why = ""
    for attempt in (1, 2, 3):
        try:
            return _prove(gc, graph, progress, stamp, manifest, opener, rows, record, work, size, task_class, log, check, why)
        except Restart as e:
            log(f"proof cancelled ({e}): it restarts from the first address (attempt {attempt} of 3)")
            why = str(e)
            progress = progress_of(gc, graph)
    raise Stop(f"the proof of graph {graph} was cancelled three times by writes: suspend them for the duration of the proof")


def _prove(gc, graph, progress, stamp, manifest, opener, rows, record, work, size, task_class, log, check=None, why=""):
    stats = stats_of(gc, graph)
    whole = loaded(progress)
    held = {"terms.gz": progress["terms"], "values.gz": stats["values"], "links.gz": stats["links"],
            "incoming.gz": 0 if whole else progress["incoming"]}
    wanted = {"terms.gz": manifest["addresses"], "values.gz": manifest["values"], "links.gz": manifest["links"],
              "incoming.gz": manifest["links"]}
    if whole:
        gaps = [f"{held[name]} lines of {name} instead of {wanted[name]}" for name in ("terms.gz", "values.gz", "links.gz")
                if held[name] != wanted[name] and not (name == "terms.gz" and held[name] > wanted[name])]
        if gaps:
            raise Stop(f"graph {graph} does not match this sorted set: it holds " + ", ".join(gaps)
                       + ". If it has gained or lost triples since it was loaded, they must be undone, or the graph loaded again")
        held["terms.gz"] = wanted["terms.gz"]
    else:
        over = [name for name in wanted if held[name] > wanted[name]]
        if over:
            raise Stop(f"graph {graph} holds more lines than this sorted set ({', '.join(over)}): it is not its own")
    resumed = progress["adopting"] == stamp
    token = uuid.uuid4().hex[:8]
    # The log says whether the proof resumes or starts again. It starts again when GreyCat no longer holds a proof under
    # way for this set: a write has gone through, or this is a first proof.
    if resumed:
        log(f"proof resumed where GreyCat stands: {progress['adopt_terms']} addresses, {progress['adopt_values']} values, "
            f"{progress['adopt_links']} links already compared")
    elif why or any(row["pass"] == PROOF[0][0] for row in rows):
        reason = why or "GreyCat holds no proof under way for this set (first proof of this set, or a write since the last slice)"
        log(f"proof started again at its first address: {reason}")
        tracking(record, PROOF[0][0], 0, f"proof started again, {reason}")
    for name, file, fn, key, cut in PROOF:
        done = progress[key] if resumed else 0
        expected = held[file]
        if (resumed and done == expected) or (expected == 0 and file != "terms.gz"):
            continue
        with opener(file) as path:
            send = sender(gc, graph, name, fn, work, task_class, token=token, extra=(stamp,), before=check)
            lines = itertools.islice(bulk_sort.read_gz(verified(path, file, manifest)), expected)
            try:
                # a proof that starts from its first line does not read the log: its slices restart from 0
                total = load_pass(name, lines, send, rows if done else [], record, size=size, held=done, cut=cut or subject_slices)
            except common.TaskError as e:
                if "the proof starts again" in str(e) or common.conflicting(str(e)):
                    raise Restart("a write landed during the proof") from e
                raise
        if total != expected:
            raise Stop(f"{name}: {total} lines compared, {expected} expected")
        if not resumed:
            # the proof has just restarted from its first address: GreyCat has forgotten what was already compared
            resumed, progress = True, {**progress, "adopt_values": 0, "adopt_links": 0, "adopt_incoming": 0}
    try:
        # as a background task: the end of the proof goes through the extra addresses and the ghosts of the value index,
        # and GreyCat's native timeout cuts a direct call (see `long_call`)
        long_call(gc, "bulk_api::bulk_adopt", [graph, held["terms.gz"], held["values.gz"], held["links.gz"], held["incoming.gz"], stamp], task_class)
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise
        text = refusal(e)
        if "the proof starts again" in text or common.conflicting(text):
            raise Restart("a write landed at the end of the proof") from e
        raise Stop(f"proof refused by GreyCat: {text}") from e
    except common.TaskLost:
        raise
    except common.TaskError as e:
        # The end of the proof is a task: its refusal arrives through the task state, and is recognised here. Otherwise
        # the loader would stop after all the slices instead of starting again.
        if "the proof starts again" in str(e) or common.conflicting(str(e)):
            raise Restart("a write landed at the end of the proof") from e
        raise Stop(f"proof refused by GreyCat: {e}") from e
    log(f"graph bound to this sorted set after comparing {held['terms.gz']} addresses, {held['values.gz']} values "
        f"and {held['links.gz']} links" + ("" if whole else f", and {held['incoming.gz']} incoming links (the start of the set: "
                                          "the load is not finished)"))


def bind(gc, graph, progress, stamp, manifest, opener, rows, record, work, size=SLICE_SIZE, task_class=TASK_CLASS, log=print,
         check=None):
    """Binds the graph to the sorted set, before any other action. Returns the graph's progress afterwards.
    - A new graph takes the set's stamp (bulk_stamp).
    - A graph already bound to this set: GreyCat confirms it (bulk_stamp).
    - Any other graph that holds resources, bound to nothing or to another set, is not taken at its word: see `prove`.
      The proof changes the graph's progress (derived passes reset): the progress is read again."""
    if progress["terms"] == 0 or progress["sort"] == stamp:
        gc.call("bulk_api::bulk_stamp", [graph, stamp], 60)
        return progress
    prove(gc, graph, progress, stamp, manifest, opener, rows, record, work, size, task_class, log, check)
    return progress_of(gc, graph)


def announce(gc, graph, stamp, manifest, words, objects=False):
    """Announces to GreyCat the number of lines of each pass, according to the manifest: it will refuse to declare
    complete an index that does not have that number of lines. Returns the passes without a count in the manifest."""
    made, missing = made_of(manifest), []
    for name, key in counted_passes(words, objects).items():
        if key in manifest:
            gc.call("bulk_api::bulk_expect", [graph, stamp, name, manifest[key], made.get(name, 0)], 60)
        else:
            missing.append(name)
    return missing


# The head of GreyCat's refusal of a hold request (bulk_api.gcl, `Bulk::HELD`): at the start of the message, before the
# graph name. The silence and the lease can be read whatever the length of that name.
HELD_HEAD = re.compile(r"hold-taken (-?\d+) (\d+): ")


class Lost(Stop):
    """This launch no longer holds the graph: it stops, and reopens nothing."""


class Hold:
    """This launch's hold on the graph, and its heartbeats.
    Without a lease, a loader killed outright would leave the graph held for ever: starting it again would be refused,
    and the only way out (`RELEASE_HOLD=1`, then a new launch) would open the graph in between, where a single write cancels
    the whole proof.
    The hold therefore carries a lease (`bulk_api::bulk_hold`): the loader sends a heartbeat every quarter of the lease
    (`bulk_api::bulk_beat`), and GreyCat only lets another launch take the hold over after a silence longer than the
    lease. The graph never opens in between, and the proof under way stays valid.
    As long as the loader sends heartbeats, any other launch is refused: two live loaders on one graph remain impossible.
    A loader silent for longer than its lease (frozen, cut off from GreyCat) loses its hold. It is not up to the loader
    to stop in time: each of its calls carries the launch's mark (`SignedClient`), and GreyCat refuses those of a launch
    that no longer holds the graph. A heartbeat answered with "false" only saves it from uploading a slice for nothing.
    `force` (TAKE_OVER_HOLD=1): the operator says that the previous loader is dead. The hold is taken over at once. The
    operator's word counts for the launch's first request, not for the later ones: otherwise, after losing GreyCat, the
    loader would ask for its hold again "by force", and snatch it from a launch that took it rightfully in the meantime.
    `pause(done, every)`: the wait between two heartbeats, true once the hold is given back (`stop`). By default
    `done.wait(every)`; the tests replace it so as not to wait a quarter of a lease."""

    def __init__(self, gc, graph, stamp, mark, lease=LEASE, log=print, force=False, sleep=time.sleep, pause=None):
        self.gc, self.graph, self.stamp, self.mark, self.lease, self.log = gc, graph, stamp, mark, lease, log
        self.force, self.sleep = force, sleep
        self.pause = pause or (lambda done, every: done.wait(every))
        self.asked = False       # the hold was requested: GreyCat may have held the graph for this launch
        self.refused = False     # GreyCat refused the last request: the graph belongs to another loader, nothing to reopen
        self.granted = False     # GreyCat granted at least one request
        self.lost = threading.Event()
        self._done = threading.Event()
        self._thread, self._turn = None, 0

    def _ask(self):
        return retry_on_conflict(lambda: self.gc.call("bulk_api::bulk_hold", [self.graph, self.stamp, self.mark, self.lease, self.force], 60))

    def take(self):
        """Holds the graph for this launch, or takes over the hold of a dead loader. Refused because another loader holds
        the graph: waits for the end of its lease, then asks again. If that loader has sent a heartbeat in the
        meantime, it is alive: stop, reopening nothing. Still refused after `TAKE_WAITS` waits: stop too, reopening
        nothing.
        Every granted request resets the state of the hold and starts the heartbeats again: a hold lost then granted
        again is no longer reported as lost."""
        seen, waited = None, 0
        while True:
            # Before the request: GreyCat may grant it without the answer being read (a signal during the wait).
            # `refused` is reset to false here: the refusal of the previous request would stop the exit from reopening.
            self.asked, self.refused = True, False
            try:
                answer = self._ask()
            except Stop as e:
                # GreyCat answered with a refusal: it held nothing for this launch, which will have nothing to reopen
                self.refused, self.force = True, False
                text = getattr(e, "said", None) or str(e)
                found = HELD_HEAD.match(text)
                if found is None:
                    raise
                silent, allowed = int(found.group(1)), int(found.group(2))
                if seen is not None and silent < seen[0] + seen[1]:
                    raise Stop(f"another loader is alive on graph {self.graph}: it sent a heartbeat {silent} s ago. Two "
                               "loaders do not run on the same graph: this one stops and reopens nothing") from e
                if waited == TAKE_WAITS:
                    raise Stop(f"graph {self.graph} is still held by another launch after {TAKE_WAITS} waits for the end of "
                               f"its lease (seen {silent} s ago, lease of {allowed} s): GreyCat still refuses to hand over "
                               "its hold. This loader stops and reopens nothing. Read the graph's state (bulk_progress); if "
                               "the other loader is dead, start again with TAKE_OVER_HOLD=1") from e
                waited += 1
                wait = max(1, allowed - silent + 1)
                self.log(f"graph {self.graph} held by another launch, seen {silent} s ago (lease of {allowed} s): waiting "
                         f"{wait} s. If it sends no more heartbeats, its hold is taken over without the graph opening")
                seen = (silent, wait)
                self.sleep(wait)
                continue
            self.force = False
            if answer is True:
                self._granted()
            return answer

    def _granted(self):
        """The hold has just been granted to this launch: state reset, heartbeats started again."""
        self.granted = True
        self.lost.clear()
        self._turn += 1
        self._thread = None
        self.start()

    def start(self):
        """Starts the heartbeats of the hold, in a thread of their own: they carry on during a download or a task.
        `take` calls it at each granted request; calling it again does nothing."""
        if self._thread is None and not self._done.is_set():
            self._thread = threading.Thread(target=self._beats, args=(self._turn,), name="heartbeats", daemon=True)
            # The thread is born with the stop signals blocked, and keeps them so: only the main thread receives them.
            # Otherwise a signal held back by the reopening (`reopen`) would go through this thread and cut it anyway.
            held = None
            try:
                held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
            except (AttributeError, ValueError, OSError):
                pass
            try:
                self._thread.start()
            finally:
                _release(held)

    def _beats(self, turn):
        """The heartbeats of a granted request (`turn`). A request granted later starts its own: this thread then stops,
        and what it learns about an earlier hold no longer counts."""
        every = max(1.0, self.lease / 4)
        while not self.pause(self._done, every):
            if turn != self._turn:
                return
            try:
                if self.gc.call("bulk_api::bulk_beat", [self.graph, self.stamp, self.mark], BEAT_WAIT) is False:
                    if turn == self._turn:
                        self.lost.set()
                    return
            except Exception as e:  # noqa: BLE001, GreyCat is not answering for a moment: the next heartbeat will go through
                # logged, so that a takeover of the hold by another launch, once the lease has passed, is explained
                self.log(f"heartbeat did not go through ({type(e).__name__}: {e}): the next one in {every:.0f} s, lease of {self.lease} s")

    def check(self):
        """Stops this launch if it no longer holds the graph: called before each signed call (`SignedClient`)."""
        if self.lost.is_set():
            raise Lost(f"this launch no longer holds graph {self.graph}: another launch took the hold over after a silence longer "
                       "than the lease, or the graph was reopened by hand. This loader stops, and reopens nothing")

    def stop(self):
        self._done.set()


class SignedClient:
    """The GreyCat client of the load while the graph is held: everything `_load` calls goes through it.
    Every call that writes or changes the state of the load goes signed with the launch's mark (`common.Signed`): proof
    and pass slices, binding to the set, end of the proof, announcements, index resets, end declarations.
    GreyCat refuses it when the graph is not held under this mark. The loader does not have to stop by itself in time:
    if it has lost its hold, it can change nothing more. Here it recognises that refusal (`Lost`) and stops.
    Reads (`bulk_progress`, `stats`) go as they are."""

    def __init__(self, gc, hold):
        self.gc, self.hold = gc, hold

    def __getattr__(self, name):
        return getattr(self.gc, name)

    def call(self, fn, args=(), timeout=1800):
        return self._under(fn, args, lambda sent: self.gc.call(fn, sent, timeout))

    def call_task(self, fn, args=(), task_class=TASK_CLASS, **more):
        return self._under(fn, args, lambda sent: self.gc.call_task(fn, sent, task_class, **more))

    def put_file(self, path, data, **more):
        self.hold.check()  # a slice is not uploaded for nothing
        return self.gc.put_file(path, data, **more)

    def _under(self, fn, args, send):
        hold = self.hold
        if not common.signable(fn):
            return send(list(args))
        hold.check()
        try:
            return send(common.Signed(args, hold.mark))
        except urllib.error.HTTPError as e:
            if said(e).startswith(common.LOST_HEAD):
                raise self._lost(fn) from e
            raise  # the refusal read stays on the error (`common.said`), for whoever reads it next
        except common.TaskError as e:
            if (e.said or "").startswith(common.LOST_HEAD):
                raise self._lost(fn) from e
            raise

    def _lost(self, fn):
        self.hold.lost.set()
        return Lost(f"this launch no longer holds graph {self.hold.graph}: GreyCat refused {fn}, and nothing was done. "
                    "Another launch took the hold over after a silence longer than the lease, or the graph was reopened by "
                    "hand. This loader stops, and reopens nothing")


def lost_greycat(error):
    """True for an error that says GreyCat is no longer answering or has restarted, not that it refuses."""
    return isinstance(error, common.TaskLost) or (common.passing(error) and not isinstance(error, common.TaskLate))


def moved_on(error):
    """True for the refusal of a slice that is not the next one: the graph holds more than the loader has just read.
    A slice started earlier has finished in the meantime: by this launch before GreyCat was lost, or by a dead loader
    whose hold this launch has taken over."""
    return isinstance(error, common.TaskError) and ("this slice comes after" in str(error) or "slice starts at" in str(error))


def back_again(act, back=BACK, sleep=time.sleep, clock=time.monotonic, said=None):
    """Runs `act`, an action GreyCat can safely receive twice, and runs it again as long as GreyCat does not answer:
    after 2 s, then 4, up to 30 s between two attempts, `back` seconds at most. `said(error)` is called on the first
    failed attempt. A refusal from GreyCat is raised at once."""
    wait, spent, told = 2.0, 0.0, False
    while True:
        began = clock()
        try:
            return act()
        except Exception as again:  # noqa: BLE001, sorted by `lost_greycat`
            spent += clock() - began
            if not lost_greycat(again):
                raise
            if spent >= back:
                raise Stop(f"GreyCat did not come back within {back:.0f} s ({type(again).__name__}: {again})") from again
            if said is not None and not told:
                said(again)
                told = True
            sleep(wait)
            spent += wait
            wait = min(wait * 2, 30.0)


def steady(run, hold, log=print, back=BACK, resumes=RESUMES, sleep=time.sleep, clock=time.monotonic):
    """Runs `run`, the load. If GreyCat stops answering or restarts along the way, the loader does not stop: it waits
    for GreyCat to come back, `back` seconds at most, takes its hold again (the hold is written to storage, so GreyCat
    comes back with the graph held), then runs `run` again, which reads where GreyCat stands and carries on from there.
    A slice refused because it is not the next one (`moved_on`): `run` is run again in the same way, without waiting,
    and reads where GreyCat stands. Without this, restarting a loader killed during a slice that finishes after the
    restart would send the same slice again, be refused, stop and reopen the graph, with a proof under way.
    `resumes` resumptions at most, of both kinds: beyond that, or if GreyCat does not come back in time, it stops."""
    done = 0
    while True:
        try:
            return run()
        except Exception as e:  # noqa: BLE001, sorted by `lost_greycat` and `moved_on`
            lost = lost_greycat(e)
            if not lost and not moved_on(e):
                raise
            if done >= resumes:
                if lost:
                    raise Stop(f"GreyCat was lost {done + 1} times ({type(e).__name__}: {e}): the loader stops (RECOVERIES_MAX={resumes})") from e
                raise Stop(f"a slice was refused {done + 1} times because it is not the next one ({e}): the loader "
                           f"stops (RECOVERIES_MAX={resumes})") from e
            done += 1
            if not lost:
                log(f"slice refused, GreyCat already holds more ({e}): a slice started earlier has finished in the meantime. "
                    f"Nothing is written twice: the load reads where GreyCat stands and carries on (resumption {done} of {resumes} at most)")
                continue
            log(f"GreyCat is not answering or has restarted ({type(e).__name__}: {e}): waiting for it to come back, {back:.0f} s at most "
                f"(RECOVERY_WAIT_SECONDS)")
            back_again(hold.take, back, sleep, clock)
            log(f"GreyCat is back, graph still held by this launch: the load resumes where GreyCat stands "
                f"(resumption {done} of {resumes} at most)")


def load(gc, graph, opener, rows, record, work, manifest, words=False, size=SLICE_SIZE, district=None, task_class=TASK_CLASS,
         log=print, stamp=None, redo_keys=False, redo_words=False, lease=LEASE, force=False, back=BACK, resumes=RESUMES,
         sleep=time.sleep, pause=None, objects=False, redo_objects=False):
    """Loads a sorted graph into GreyCat, or resumes its load where GreyCat stands.
    `opener(file name)` returns a context that gives the local path of a sorted file.
    `rows` is the log already written, `record(line)` appends a line to it. `manifest` is the sort manifest.
    `redo_keys` and `redo_words` ask for an index to be emptied then reloaded (RELOAD_VALUE_KEYS, RELOAD_WORDS).
    `objects` asks for the object sets (LOAD_OBJECTS), `redo_objects` for them emptied then reloaded (RELOAD_OBJECTS).
    `lease`: the lease of the hold (HOLD_LEASE_SECONDS); `force`: take over the hold of a dead loader without waiting (TAKE_OVER_HOLD);
    `back`, `resumes`: the wait for GreyCat to come back and the number of resumptions (see `steady`);
    `pause`: the wait between two heartbeats (see `Hold`).
    Returns the graph's counters."""
    words = words or redo_words
    if words and "words" not in manifest:
        raise Stop("the word index is requested, but the manifest does not count the words: run the sort again "
                   "with SORT_WORDS_ONLY=1")
    objects = objects or redo_objects
    if objects and "objects" not in manifest:
        raise Stop("the object sets are requested, but the manifest does not count them: run the sort again "
                   "with SORT_OBJECTS_ONLY=1")
    need_digests(manifest, (["words.gz"] if words else []) + (["objects.gz"] if objects else []))
    stamp = stamp_of(manifest) if stamp is None else stamp

    def absent(error):
        log(f"GreyCat is not answering at start-up ({type(error).__name__}: {error}): waiting for it to come back, {back:.0f} s at most "
            "(RECOVERY_WAIT_SECONDS)")

    # The wait for GreyCat to come back also covers start-up: creating the graph, which does nothing to a graph that
    # exists, and the first hold. Without it, a loader started while GreyCat restarts would exit at once, and nothing
    # more would happen.
    back_again(lambda: gc.call("load_api::create_graph", [graph, 0, 256, None, district], 60), back, sleep, said=absent)
    # The graph is closed to single writes for the duration of the load, and reopened at the end whatever happens.
    # A write may cancel a proof, make a whole word slice fail, or skew a count if it lands after an index is emptied:
    # GreyCat refuses these writes, and says why, rather than relying on an instruction.
    # The hold belongs to this launch: the set's stamp and a mark drawn here. A second loader started on the same graph
    # is refused at this call, with the reason, and reopens nothing on its way out.
    mark = random.SystemRandom().randrange(1, 10**18)
    hold = Hold(gc, graph, stamp, mark, lease, log, force, sleep, pause)
    # this launch's log, earlier lines included: the slice numbers of a resumed pass read it
    run_log = [dict(row) for row in rows]

    def noted(row):
        run_log.append({key: str(value) for key, value in row.items()})
        record(row)

    stats = None
    # The hold and its log line are inside the zone that reopens: otherwise a signal received while the loader waits
    # for GreyCat's answer, with the graph already held, would exit without reopening.
    opened = False
    try:
        back_again(hold.take, back, sleep, said=absent)
        log(f"graph {graph} closed to single writes for the duration of the load; reads carry on")
        # every call of the load that writes goes signed with this launch's mark (`SignedClient`)
        client = SignedClient(gc, hold)

        def run():
            _load(client, graph, opener, run_log, noted, work, manifest, words, size, task_class, log, stamp, redo_keys, redo_words,
                  hold.check, objects, redo_objects)
            # The counters are read before reopening: the writes held at the door come back as soon as it opens, and a
            # link written at that moment would make the loader exit on "pending: 1 instead of 0".
            return stats_of(gc, graph)

        stats = steady(run, hold, log, back, resumes, sleep)
    finally:
        # Reopening first: it blocks the stop signals from its first step, and a second signal received before it would
        # exit without reopening. A heartbeat sent meanwhile changes nothing: a heartbeat never holds.
        try:
            if hold.lost.is_set():
                # the hold belongs to another launch, or the graph was reopened by hand: nothing to reopen
                log(f"WARNING: graph {graph} was no longer held by this loader: reopened by hand, or taken over by another "
                    "launch. Nothing is reopened. GreyCat has refused this loader's calls since then: it changed nothing")
            elif hold.asked and not hold.refused:
                # a launch refused at the hold reopens nothing: the graph belongs to another loader
                opened = reopen(gc, graph, log, stamp, mark, hold.granted)
        finally:
            hold.stop()
    if isinstance(stats, dict) and opened:
        stats = {**stats, "closed": 0}
    if stats is not None and not opened:
        # The load went through, but the graph was not reopened: reopening failed, or this launch no longer held the
        # graph (the message is written above). The loader does not end on "compliant with the manifest", exit code 0,
        # with the graph closed to single writes.
        raise Stop(f"load finished, but graph {graph} was not reopened to writes by this loader (see above). "
                   "Reopen the graph with RELEASE_HOLD=1 if it is still held, then verify the graph (verify.py)")
    return stats


def reopen(gc, graph, log=print, stamp=None, mark=None, granted=True):
    """Reopens the graph to writes: this launch's hold (`stamp`, `mark`), or any hold without them (by hand, RELEASE_HOLD=1).
    Returns true if GreyCat says it has reopened it. "Reopened" is written only in that case: a graph reopened by hand
    in the meantime, renamed or deleted is reported as such.
    A failure does not hide the error under way: it is reported, along with the exit."""
    # During the reopening, the stop signals are blocked: a second signal (Ctrl-C twice, TERM from the platform then
    # HUP from the terminal) would cut the call, and the graph would stay held. They are released afterwards, and the
    # loader then exits as requested.
    # They are released by every exit of the function, errors included. An exit through an error that is not an
    # Exception would leave them blocked for the rest of the process, and for every process it starts afterwards: in
    # the test suite, the GreyCat servers started after such a test would no longer receive the stop order.
    held = None
    try:
        held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
    except (AttributeError, ValueError, OSError):
        pass
    try:
        return _reopen(gc, graph, log, stamp, mark, granted)
    finally:
        _release(held)


# How many seconds reopening waits for GreyCat. The stop signals are blocked during that time: with 300 s, a silent
# GreyCat would hold the loader for five minutes with no way to stop it other than killing it. The call writes four
# fields: it answers in under a second, or GreyCat is not answering.
REOPEN_WAIT = 30


def _reopen(gc, graph, log, stamp, mark, granted=True):
    try:
        if stamp is None:
            opened = retry_on_conflict(lambda: gc.call("bulk_api::bulk_open", [graph], REOPEN_WAIT))
        else:
            opened = retry_on_conflict(lambda: gc.call("bulk_api::bulk_release", [graph, stamp, mark], REOPEN_WAIT))
    except BaseException as e:  # noqa: BLE001, GreyCat is no longer answering, or a second signal: the loader logs it
        log(f"WARNING: graph {graph} stays closed to writes ({type(e).__name__}: {e}). Start the loader again with "
            "the same settings: it takes this hold over once the lease has passed, without the graph opening, and carries "
            "on where GreyCat stands. To reopen the graph by hand, without loading anything: RELEASE_HOLD=1")
        if not isinstance(e, Exception):
            raise
        return False
    if opened is True:
        log(f"graph {graph} reopened to writes")
    elif stamp is None:
        log(f"graph {graph}: it was not closed to writes, nothing to reopen")
    elif not granted:
        # the hold request went out, its answer was not read (stop requested): GreyCat had not granted it
        log(f"graph {graph}: the requested hold had not been granted to this launch, nothing to reopen")
    else:
        log(f"WARNING: graph {graph} was no longer held by this loader: reopened by hand, taken over by another "
            "launch, renamed or deleted during the load. What was loaded since then may conflict with other writes")
    return opened is True


def _release(held):
    """Releases the signals blocked during the reopening."""
    if held is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)


def _load(gc, graph, opener, rows, record, work, manifest, words, size, task_class, log, stamp, redo_keys, redo_words, check=None,
          objects=False, redo_objects=False):
    """The load itself, with the graph closed to single writes (see `load`)."""
    # where GreyCat stands: it is the authority, not the log
    progress = progress_of(gc, graph)
    with contextlib.ExitStack() as kept:
        checked = {}

        def keep(file):
            """Downloads a sorted file, checks it against the manifest, and keeps it until its pass: it is the file
            checked before an index is emptied that reloads the index, not another one downloaded later."""
            checked[file] = verified(kept.enter_context(opener(file)), file, manifest)

        # the graph is bound to this sorted set before anything else: nothing is emptied or written from another sort
        progress = bind(gc,graph, progress, stamp, manifest, opener, rows, record, work, size, task_class, log, check)
        emptied = {}
        for asked, decide, fn, file, counts, label in (
                (redo_keys, keys_to_reset, "bulk_api::bulk_reset_value_keys", "keys.gz", {"value_keys": 0, "finished": False}, "RELOAD_VALUE_KEYS"),
                (redo_words, words_to_reset, "bulk_api::bulk_reset_words", "words.gz", {"words": 0, "words_finished": False}, "RELOAD_WORDS"),
                (redo_objects, objects_to_reset, "bulk_api::bulk_reset_objects", "objects.gz",
                 {"objects": 0, "objects_finished": False}, "RELOAD_OBJECTS")):
            if asked and progress["terms"] == 0:
                # a graph that holds nothing has no index to empty: the load that follows writes them all
                log(f"{label}: the graph holds nothing yet, nothing to empty")
            elif asked:
                reset, why = decide(progress, manifest)
                if reset:
                    # the file that will reload the index is checked before the index is emptied
                    keep(file)
                    was_loaded = loaded(progress)
                    # As a background task: the reset throws away a whole index (117 million lines on DBpedia), and
                    # GreyCat's native timeout cuts a direct call. Cut, it would be cancelled after the whole proof, and
                    # every new launch would fail at the same place (see `long_call`).
                    retry_on_conflict(lambda fn=fn: long_call(gc, fn, [graph, stamp], task_class))
                    emptied.update(counts)
                    if "finished" in counts:
                        # emptying the value index changes nothing in what the graph holds: it stays "loaded"
                        emptied["loaded"] = was_loaded
                log(f"{label}: {why}")
        if emptied:
            # what has just been emptied must be reloaded, whatever happens: the pass restarts from zero
            progress = {**progress_of(gc, graph), **emptied}
        announce(gc, graph, stamp, manifest, words, objects)
        wanted = plan(progress, False)
        token = uuid.uuid4().hex[:8]
        log(f"progress in GreyCat: {json.dumps(progress)}; passes to send: {', '.join(wanted) or 'none'}"
            + (", then the words if their index is not complete" if words else "")
            + (", then the object sets if they are not complete" if objects else ""))
        for name in wanted:
            _, in_log = done_lines(rows, name)
            if in_log != held_lines(progress, name):
                log(f"pass {name}: GreyCat holds {held_lines(progress, name)} lines, the log {in_log}: "
                    f"resuming at {held_lines(progress, name)}")

        def run(name, file, fn, held):
            # the file's content is compared with the manifest fingerprint before its first slice goes
            with contextlib.ExitStack() as mine:
                path = checked.get(file) or verified(mine.enter_context(opener(file)), file, manifest)
                # each slice carries the set's stamp: GreyCat refuses it if the graph is bound to another set
                send = sender(gc, graph, name, fn, work, task_class, token=token, extra=(stamp,), before=check)
                total = load_pass(name, bulk_sort.read_gz(path), send, rows, record, size=size, held=held)
            expected = manifest.get(MANIFEST_COUNTS[name])
            if expected is not None and total != expected:
                raise Stop(f"pass {name}: {total} lines written, the manifest announces {expected}")
            log(f"pass {name}: {total} lines written" + (", as many as the manifest" if expected is not None else
                                                          ", the manifest does not give its count"))

        for name, file, fn in PASSES:
            held = held_lines(progress, name)
            if name in wanted and held > 0 and held == manifest.get(MANIFEST_COUNTS[name]):
                # nothing to send: the file is not even downloaded
                log(f"pass {name}: already fully written ({held} lines, as many as the manifest)")
            elif name in wanted:
                run(name, file, fn, held)
        if not progress["finished"]:
            long_call(gc, "bulk_api::bulk_finish", [graph, stamp], task_class)
        if words:
            # The word index: one more pass, on a graph that is already complete. Its state is read again now: a new
            # graph only announces its word index as "to be loaded" once it has received its addresses.
            now = {**progress_of(gc, graph), **{k: v for k, v in emptied.items() if k.startswith("words")}}
            if plan(now, True)[-1:] == [WORDS_PASS[0]]:
                run(*WORDS_PASS, held_lines(now, WORDS_PASS[0]))
                long_call(gc, "bulk_api::bulk_words_finish", [graph, stamp], task_class)
        if objects:
            # The object sets: one more pass, on a graph whose load is finished, under the same hold. GreyCat refuses
            # it on a graph that received or lost triples one by one since its sorted files.
            now = {**progress_of(gc, graph), **{k: v for k, v in emptied.items() if k.startswith("objects")}}
            if not now["objects_finished"]:
                run(*OBJECTS_PASS, held_lines(now, OBJECTS_PASS[0]))
                long_call(gc, "bulk_api::bulk_objects_finish", [graph, stamp], task_class)


def objects_requested(asked, redo, manifest):
    """Whether the object sets are loaded, and why. `asked`: LOAD_OBJECTS, None when it is not set; `redo`:
    RELOAD_OBJECTS, which asks for them whatever LOAD_OBJECTS says. Not set, they are loaded when the manifest counts
    them: a set sorted without them (before SORT_OBJECTS_ONLY) leaves them out, and says so."""
    if redo:
        return True, "object sets: RELOAD_OBJECTS=1, emptied then loaded again"
    if asked is not None:
        return asked, f"object sets: LOAD_OBJECTS={int(asked)}"
    if "objects" in manifest:
        return True, "object sets: loaded, the manifest counts them (LOAD_OBJECTS=0 leaves them out)"
    return False, ("object sets: not loaded, the sorted set has none. SORT_OBJECTS_ONLY=1 then LOAD_OBJECTS=1 add them: "
                   "without them, SELECT DISTINCT ?o WHERE { ?s <p> ?o } reads every triple of the predicate")


def main():
    graph = os.environ["TARGET_GRAPH"]
    # the settings are read before anything else: a badly written switch stops the loader here
    print(f"bulk loader, graph {graph}: reading the settings", flush=True)
    redo_keys, redo_words = common.switch(os.environ, "RELOAD_VALUE_KEYS"), common.switch(os.environ, "RELOAD_WORDS")
    # emptying the word index without reloading it would leave it empty: RELOAD_WORDS also asks for the word pass
    words = common.switch(os.environ, "LOAD_WORDS") or redo_words
    # LOAD_OBJECTS not set: decided once the manifest is read (`objects_requested`)
    asked_objects = common.switch(os.environ, "LOAD_OBJECTS") if os.environ.get("LOAD_OBJECTS", "") != "" else None
    redo_objects = common.switch(os.environ, "RELOAD_OBJECTS")
    force = common.switch(os.environ, "TAKE_OVER_HOLD")
    # DISTRICT_SIZE is read here, with the others, before the Cellar and the GreyCat session
    district = common.district_size()
    if force:
        # reported at every launch: left in place, the setting snatches the hold at every restart of the automation
        # application
        print("WARNING: TAKE_OVER_HOLD=1. This launch takes the graph's hold without waiting for a lease to end, even from a "
              "live loader: the operator says that the previous loader is dead. REMOVE THIS SETTING as soon as this launch "
              "has started: as long as it stays, every restart of the automation application does the same", flush=True)
    if common.switch(os.environ, "RELEASE_HOLD"):
        # The way out for a loader killed outright, which left the graph closed to writes: nothing else is done, and
        # nothing else is required but the graph name (not even SORTED_SET_PREFIX).
        reopen(common.target(), graph, lambda text: print(text, flush=True))
        return
    prefix = os.environ["SORTED_SET_PREFIX"].rstrip("/")
    results = common.results_prefix()
    work = common.work_dir()
    work.mkdir(parents=True, exist_ok=True)
    s3 = common.s3_client()
    # the loader log, persisted in the Cellar under this name
    log_path = work / f"bulk_load_{file_name(graph)}.csv"
    # absent: first load of this graph. Any other error stops the loader (common.if_present).
    common.if_present(lambda: s3.download_file(common.BUCKET, f"{results}/{log_path.name}", str(log_path)))
    rows = []
    if log_path.exists():
        with open(log_path, newline="") as f:
            rows = list(csv.DictReader(f))
    manifest = json.loads(s3.get_object(Bucket=common.BUCKET, Key=f"{prefix}/manifest.json")["Body"].read())
    objects, why = objects_requested(asked_objects, redo_objects, manifest)
    print(why, flush=True)
    # opening the session also waits for GreyCat to come back: the platform often restarts both applications together
    gc = back_again(common.target, sleep=lambda seconds: time.sleep(seconds), said=lambda error: print(
        f"GreyCat is not answering when the session opens ({type(error).__name__}: {error}): waiting for it to come back, "
        f"{BACK:.0f} s at most (RECOVERY_WAIT_SECONDS)", flush=True))
    print(f"{os.environ['TARGET_NAME']}: graph {graph}, bulk load from {prefix}, slices of {SLICE_SIZE} lines, "
          f"class {TASK_CLASS}, {len(rows)} slices in the log", flush=True)
    t0 = time.time()
    unsent = []
    with open(log_path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if not rows:
            writer.writeheader()

        def upload_log():
            """Uploads the log to the Cellar. It is only used for monitoring: recovery follows GreyCat. A failed upload
            therefore does not stop the load: it is reported, and tried again with the next line, which uploads the
            whole log. Returns true if the log is uploaded."""
            try:
                s3.upload_file(str(log_path), common.BUCKET, f"{results}/{log_path.name}")
            except Exception as e:  # noqa: BLE001, any Cellar failure, beyond boto3's retries
                unsent.append(e)
                print(f"WARNING: log upload failed ({type(e).__name__}: {e}): it will be tried again with the next line; "
                      "the load carries on", flush=True)
                return False
            if unsent:
                print(f"log uploaded, with the lines of the {len(unsent)} failed uploads", flush=True)
                unsent.clear()
            return True

        def record(row):
            writer.writerow({"note": "", **row})
            f.flush()
            upload_log()
            if row["pass"] == TRACKING:
                print(f"log: {row['note']}", flush=True)
            else:
                print(f"{row['pass']}: slice {row['slice']}, {row['lines']} lines, {row['seconds']} s; "
                      f"{time.time() - t0:.0f} s since the start", flush=True)

        try:
            # the indexes are only emptied in `load`, once the graph is bound to the sorted set
            stats = load(gc, graph, lambda file: common.local_copy(s3, f"{prefix}/{file}"), rows, record, work, manifest, words,
                         district=district, log=lambda text: print(text, flush=True),
                         redo_keys=redo_keys, redo_words=redo_words, force=force, objects=objects, redo_objects=redo_objects)
        finally:
            # the last upload may have failed: it is tried again on exit, whatever the exit
            f.flush()
            if unsent and not upload_log():
                print(f"WARNING: the log could not be uploaded to the Cellar; it stays in {log_path}", flush=True)
    print(f"counters: {json.dumps(stats)}", flush=True)
    pass_gaps, compared, skipped = comparison(progress_of(gc, graph), manifest, words, objects)
    gaps = check(stats, manifest, words, objects) + pass_gaps
    if gaps:
        raise Stop("differences from the manifest: " + "; ".join(gaps))
    print(final_message(time.time() - t0, compared, skipped, words, stats["edited"]), flush=True)
    if extra_terms(stats, manifest):
        print(f"the graph holds {extra_terms(stats, manifest)} more addresses than its set: those of triples added one by "
              "one then removed, which no longer carry anything", flush=True)


said = common.said  # what GreyCat says in an error response, in full: read once, kept on the error


def refusal(error):
    """The same refusal, cut at 500 characters: for a log line. Nothing read in it decides an action."""
    return common.plain(said(error)[:500])


class StopRequested(BaseException):
    """The platform or the operator asks for a stop (TERM, HUP). By default, Python exits without going through
    `finally`: the graph would stay closed to writes, with nothing in the log to show it. The signal becomes an exception: the
    loader reopens the graph, then exits."""


def on_stop_signal(number, frame=None):
    raise StopRequested(f"stop requested (signal {signal.Signals(number).name})")


def cli(run=main, out=print):
    """Runs the loader and returns its exit code. Every refusal is written on one "STOPPED" line, never as a traceback:
    a stop by the loader itself, a failed task, an unreadable sort, and also a call that GreyCat refuses (an index reset
    for another sorted set, a modified graph, an end declared too early)."""
    for number in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(number, on_stop_signal)
        except ValueError:  # outside the main thread (tests): no signal to catch
            pass
    try:
        run()
    except StopRequested as e:
        out(f"STOPPED: {e}. The load will resume where GreyCat stands")
        return 1
    except KeyError as e:
        out(f"STOPPED: missing setting: {e.args[0]}")
        return 1
    except (Stop, common.TaskError, bulk_sort.SortError) as e:
        out(f"STOPPED: {e}")
        return 1
    except urllib.error.HTTPError as e:
        out(f"STOPPED: GreyCat refused a call (status {e.code}): {refusal(e)}")
        return 1
    except OSError as e:
        out(f"STOPPED: GreyCat or the Cellar is not answering: {type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli(out=lambda text: print(text, flush=True)))
