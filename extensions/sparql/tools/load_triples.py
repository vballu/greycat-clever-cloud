"""Loads N-Triples files from the Cellar bucket CELLAR_BUCKET into a graph of the GreyCat triple store, through its API.

Runs in the automation application, never next to GreyCat.
The files are SOURCE_KEY (a single one), or every .nt and .nt.gz file under SOURCE_PREFIX. In that case they
are loaded in the order given by SOURCE_ORDER (name fragments, separated by commas), then from smallest to largest.
Each file is copied to the local disk of the automation application, then read as a stream. Its lines go in batches of BATCH_LINES lines to load_api::ingest, with the
automate account. A batch is one GreyCat transaction.
With TASK_CLASS (small, medium or large), each batch runs as a background task on a worker of that class.
Without it, the direct call runs on a worker of the small class, the one with the least cache.
With INITIAL_LOAD=1, the loader calls load_api::begin_load before the first file: GreyCat receives
the triples and queues the incoming links without tidying them. After the last file, it calls
load_api::end_load: GreyCat's background task then tidies the incoming links, district by district.
The loader follows this tidying in tidying_<TARGET_GRAPH>.csv until nothing is left pending.
DISTRICT_SIZE sets the number of resources per district of a graph to create.
Between two batches, the loader calls load_api::settle: if the queue of new addresses is full, GreyCat
moves them into its main dictionary, in slices taken in order. The duration recorded for a batch
includes this tidying.
With UPLOAD_BATCHES=1, the batch is not sent as call arguments: it is uploaded as a file to GreyCat
(PUT /files), then imported by a background task (load_api::import_file). GreyCat writes the arguments
of a large call to its storage far more slowly than it takes in an uploaded file.
Under results/<TARGET_NAME>/ in the Cellar:
- load_<TARGET_GRAPH>.csv: one row per batch;
- load_<TARGET_GRAPH>_files.csv: one row per fully loaded file;
- compactions_<TARGET_GRAPH>.csv: one row per compaction;
- rejects_<TARGET_GRAPH>.txt: the lines rejected by GreyCat's parser.
The logs are read back at start-up: finished files and batches already written are skipped.
A batch sent again after a stop creates no duplicate: GreyCat ignores a triple it already stores.
Every READING_EVERY_BATCHES batches, the storage size is measured. If it has grown by COMPACT_AFTER_GROWTH_GB since the last
compaction, the loader starts the online compaction (diagnostic::compact) and waits until the size stops moving.
The loader stops if GreyCat still does not answer after the retries, or if the storage still exceeds
LOAD_STORE_LIMIT_GB after a compaction. A refused batch (HTTP 4xx, task in error) is recorded and not retried:
loading goes on, then ends in failure (exit code 4) as long as the log holds a refused batch.
With STOP_ON_REFUSAL=1, a refused batch stops the load and remains to be done.
A line of more than LINE_MAX_MIB MiB (16 by default), or that is not UTF-8, is rejected before anything is sent:
the loader carries on, and says at the end of each file how many lines it rejected that way.
"""

import csv
import itertools
import os
import sys
import time
import urllib.error
from pathlib import Path

import common

# Numeric settings go through common.number: a finite number, within bounds, otherwise the tool stops and names
# the setting; never through int() or float().
BATCH_SIZE = common.number(os.environ, "BATCH_LINES", 20000, 1, 100_000_000, whole=True)
MEASURE_EVERY = common.number(os.environ, "READING_EVERY_BATCHES", 20, 1, 1_000_000, whole=True)  # batches between two readings (storage size, log upload)
RETRIES = 3
TIMEOUT = 1800
# small, medium or large; empty: direct call, in the small class. Any other value stops the loader here.
TASK_CLASS = common.choice(os.environ, "TASK_CLASS", "", ("", "small", "medium", "large"))
INITIAL = common.switch(os.environ, "INITIAL_LOAD")  # begin_load before, end_load after, then follow the tidying
DISTRICT = common.district_size()  # resources per district, for a graph to create; empty: default value
UPLOAD = common.switch(os.environ, "UPLOAD_BATCHES")  # batches uploaded as files, then imported by GreyCat
STOP_ON_REFUSAL = common.switch(os.environ, "STOP_ON_REFUSAL")
COMPACT_BYTES = int(common.number(os.environ, "COMPACT_AFTER_GROWTH_GB", 20.0, 0, 1_000_000) * 1e9)
MAX_STORE_BYTES = int(common.number(os.environ, "LOAD_STORE_LIMIT_GB", 0.0, 0, 1_000_000) * 1e9)  # 0: no limit
# The columns of the logs kept in the Cellar, read back by the next run and by verify.py: a stored format.
FIELDS = ["file", "batch", "lines", "added", "duplicates", "errors", "seconds", "status", "error",
          "timestamp", "store_bytes"]


FILE_FIELDS = ["file", "batches", "lines", "added", "duplicates", "errors", "refusals", "seconds", "timestamp"]
COMPACT_FIELDS = ["timestamp", "bytes_before", "bytes_after", "seconds"]


class Stop(Exception):
    """GreyCat no longer answers, or its storage exceeds the limit: the load stops."""


# what a written batch returns (`IngestResult`, load_api.gcl)
INGEST_FIELDS = {"added": int, "duplicates": int, "errors": int, "samples": list}


def order(keys, priority):
    """Loading order of (size, key): first by `priority` (name fragments), then by size."""
    def rank(item):
        size, key = item
        name = key.rsplit("/", 1)[-1]
        for i, part in enumerate(priority):
            if part in name:
                return (i, size, key)
        return (len(priority), size, key)
    return [key for _, key in sorted(keys, key=rank)]


class Guard:
    """Watches the storage size: compacts when it has grown by `step` bytes since the last compaction, and raises
    the `over` flag if it still exceeds `limit` afterwards."""

    def __init__(self, size, compact, step, limit=0, log=None, sleep=time.sleep, poll=20, stable=3, tries=180):
        self.size, self.compact, self.step, self.limit = size, compact, step, limit
        self.log, self.sleep, self.poll, self.stable, self.tries = log, sleep, poll, stable, tries
        self.base = None
        self.over = False

    def compact_now(self):
        """Starts the online compaction and waits until the size is the same for `stable` readings in a row."""
        before, t = self.size(), time.time()
        self.compact()
        last, same = before, 0
        for _ in range(self.tries):
            self.sleep(self.poll)
            now = self.size()
            same = same + 1 if now == last else 0
            last = now
            if same >= self.stable:
                break
        self.base = last
        if self.log is not None:
            self.log({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "bytes_before": before,
                      "bytes_after": last, "seconds": round(time.time() - t)})
        return last

    def measure(self):
        """The storage size, after a compaction if one was due."""
        now = self.size()
        if self.base is None:
            self.base = now
        if self.step and now - self.base >= self.step:
            now = self.compact_now()
        self.over = bool(self.limit) and now > self.limit
        return now


def batches(lines, size):
    """Groups the lines into batches of `size` lines, empty lines and comments included, so that the split is the
    same every time the file is read."""
    batch = []
    for line in lines:
        batch.append(line)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def done_batches(rows):
    """Batches at the start of the log already handled (written or refused), with no gap: (number of batches, lines).
    The lines matter for resuming: the batch size may change from one run to the next."""
    n, lines = 0, 0
    for row in rows:
        if int(row["batch"]) != n or row["status"] not in ("ok", "refused"):
            break
        n += 1
        lines += int(row["lines"])
    return n, lines


def send_batch(ingest, graph, batch, sleep=time.sleep):
    """Sends a batch, with retries. Returns (status, result or None, error, seconds).
    Status: ok, refused (HTTP 4xx, no retry) or failed (still failing after RETRIES attempts)."""
    err, status, result = "", "failed", None
    t = time.perf_counter()
    for attempt in range(RETRIES):
        t = time.perf_counter()
        try:
            result = ingest(graph, batch)
            return "ok", result, "", time.perf_counter() - t
        except urllib.error.HTTPError as e:
            err = str(e)[:200]
            if 400 <= e.code < 500:
                status = "refused"
                break
        except common.TaskError as e:
            err, status = str(e)[:200], "refused"
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = str(e)[:200]
        # a pause between two attempts, none after the last one: the failure is returned at once
        if attempt < RETRIES - 1:
            sleep(2 ** attempt * 10)
    return status, result, err, time.perf_counter() - t


def load(lines, graph, ingest, writer, rejects, skip=0, size=BATCH_SIZE, every=MEASURE_EVERY, measure=None,
         checkpoint=None, sleep=time.sleep, name="", skip_lines=None, stop_on_refusal=False):
    """Sends the batches from batch `skip` onwards, after skipping `skip_lines` lines already written
    (by default `skip` batches of `size` lines). Returns the totals of the batches sent.
    Every `every` batches: `measure()` gives the storage size, recorded in the log, then
    `checkpoint(batches handled)` uploads the log. The log is also uploaded at the end and on a stop."""
    totals = {"batches": 0, "lines": 0, "added": 0, "duplicates": 0, "errors": 0, "refusals": 0}
    seen, saved = skip, skip
    lines = itertools.islice(lines, skip * size if skip_lines is None else skip_lines, None)
    for i, batch in enumerate(batches(lines, size), start=skip):
        status, result, err, seconds = send_batch(ingest, graph, batch, sleep)
        if status == "refused" and stop_on_refusal:
            status = "failed"  # the batch remains to be done: a refusal must not skip its lines
        row = {"file": name, "batch": i, "lines": len(batch), "added": "", "duplicates": "", "errors": "",
               "seconds": f"{seconds:.3f}", "status": status, "error": err,
               "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "store_bytes": ""}
        if status == "ok":
            # Fail fast: read through `.get("samples") or []`, missing samples of refused lines would make the
            # answer pass for "no refusal". `IngestResult` (load_api.gcl) always carries these four fields.
            common.fields(result, INGEST_FIELDS, "load_api::ingest or load_api::import_file", Stop)
            row.update(added=result["added"], duplicates=result["duplicates"], errors=result["errors"])
            totals["added"] += result["added"]
            totals["duplicates"] += result["duplicates"]
            totals["errors"] += result["errors"]
            for sample in result["samples"]:
                rejects.write(f"{name} batch {i}: {sample}\n")
        elif status == "refused":
            totals["refusals"] += 1
        seen = i + 1
        measure_now = status != "failed" and seen % every == 0
        if measure_now and measure is not None:
            row["store_bytes"] = measure()
        writer.writerow(row)
        if status == "failed":
            if checkpoint is not None:
                checkpoint(i)
            raise Stop(f"batch {i}: {err}")
        totals["batches"] += 1
        totals["lines"] += len(batch)
        if measure_now and checkpoint is not None:
            checkpoint(seen)
            saved = seen
    if checkpoint is not None and saved != seen:
        checkpoint(seen)
    return totals


def ingest_by_file(gc, graph, batch, task_class="large", work="."):
    """Uploads the batch as an N-Triples file to GreyCat, has a background task import it
    (load_api::import_file, one transaction), then deletes the file, whether the import succeeded or not.
    An uploaded file goes much faster than a request body of the same size.
    The batch is first written line by line to a file in the `work` folder, on disk, then sent
    as a stream: holding a one-gigabyte batch three times in memory gets the loader killed."""
    name = f"import/{common.file_name(graph)}.nt"
    local = Path(work) / f"batch_{common.file_name(graph)}.nt"
    try:
        with open(local, "wb") as f:
            for line in batch:
                f.write(line.encode())
                f.write(b"\n")
        with open(local, "rb") as f:
            path = gc.put_file(name, f, size=local.stat().st_size)
    finally:
        local.unlink(missing_ok=True)
    try:
        return gc.call_task("load_api::import_file", [graph, path], task_class)
    finally:
        common.forget_file(gc, name)


TIDY_FIELDS = ["timestamp", "pending", "tidied", "links"]


def settle(call, limit=1000):
    """Has GreyCat move the pending new addresses into its dictionary, slice by slice, for as long as needed.
    `call()` moves one slice and returns what is left to move now: 0 once the queue is below its
    threshold. Returns the number of slices moved. Raises Stop if nothing completes within `limit` slices."""
    slices = 0
    while call() > 0:
        slices += 1
        if slices >= limit:
            raise Stop("the dictionary tidying never completes")
    return slices


def wait_tidy(stats, log, sleep=time.sleep, poll=30, patience=40):
    """Follows the tidying of the incoming links until none is left pending.
    `stats()` returns the graph's counters. Raises Stop if nothing moves for `patience` readings."""
    last, still = None, 0
    while True:
        s = stats()
        log({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "pending": s["pending"], "tidied": s["tidied"],
             "links": s["links"]})
        if s["pending"] == 0:
            return s
        still = still + 1 if s["pending"] == last else 0
        if still >= patience:
            raise Stop(f"the tidying has stalled: {s['pending']} links pending")
        last = s["pending"]
        sleep(poll)


def store_bytes(gc):
    """The size of the stored data, according to GreyCat (runtime::Runtime::info, debug permission)."""
    return gc.call("runtime::Runtime::info", timeout=60)["disk_data_bytes"]


def sources(s3):
    """The files to load, in order."""
    if os.environ.get("SOURCE_KEY"):
        return [os.environ["SOURCE_KEY"]]
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=common.BUCKET, Prefix=os.environ["SOURCE_PREFIX"]):
        keys += [(o["Size"], o["Key"]) for o in page.get("Contents", []) if o["Key"].endswith((".nt", ".nt.gz"))]
    return order(keys, [p for p in os.environ.get("SOURCE_ORDER", "").split(",") if p])


def refused(rows):
    """The refused batches in the log, earlier runs included: "file batch n". A refused batch is recorded and the
    load carries on (without STOP_ON_REFUSAL); so the end does not say "load complete" with exit code 0."""
    return [f"{row['file']} batch {row['batch']}" for row in rows if row.get("status") == "refused"]


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def main():
    graph = os.environ["TARGET_GRAPH"]
    results = common.results_prefix()
    work = common.work_dir()
    work.mkdir(parents=True, exist_ok=True)
    s3 = common.s3_client()
    # (the graph name goes through common.file_name in every file name)
    safe = common.file_name(graph)
    log_path, files_path = work / f"load_{safe}.csv", work / f"load_{safe}_files.csv"
    compact_path, rejects_path = work / f"compactions_{safe}.csv", work / f"rejects_{safe}.txt"
    tidy_path = work / f"tidying_{safe}.csv"
    paths = (log_path, files_path, compact_path, rejects_path, tidy_path)
    for path in paths:
        # missing: first load of this graph. Any other error stops the loader (common.if_present).
        common.if_present(lambda path=path: s3.download_file(common.BUCKET, f"{results}/{path.name}", str(path)))
    rows = read_csv(log_path)
    done = {r["file"] for r in read_csv(files_path)}
    todo = [k for k in sources(s3) if k not in done]
    news = [not p.exists() for p in paths[:3]]

    gc = common.target()
    if INITIAL:
        if DISTRICT:
            gc.call("load_api::create_graph", [graph, 0, 256, None, DISTRICT], 60)
        state = gc.call("load_api::begin_load", [graph], 60)
        print(f"initial load: districts of {state['district_size']} resources, "
              f"{state['pending']} links already pending", flush=True)
    print(f"{os.environ['TARGET_NAME']}: graph {graph}, batches of {BATCH_SIZE} lines, class {TASK_CLASS or 'small (direct call)'}, "
          f"{'file upload' if UPLOAD else 'call arguments'}, "
          f"{len(todo)} files to load, "
          f"{len(done)} already loaded", flush=True)
    t0 = time.time()
    with open(log_path, "a", newline="") as f, open(files_path, "a", newline="") as ff, \
            open(compact_path, "a", newline="") as cf, open(rejects_path, "a") as r:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        files = csv.DictWriter(ff, fieldnames=FILE_FIELDS)
        compactions = csv.DictWriter(cf, fieldnames=COMPACT_FIELDS)
        for w, new in zip((writer, files, compactions), news):
            if new:
                w.writeheader()

        def save():
            for fh in (f, ff, cf, r):
                fh.flush()
            for path in paths:
                if path.exists():  # the tidying log only exists once all files are received
                    s3.upload_file(str(path), common.BUCKET, f"{results}/{path.name}")

        def compacted(row):
            compactions.writerow(row)
            print(f"compaction: {row['bytes_before'] / 1e9:.1f} GB to {row['bytes_after'] / 1e9:.1f} GB "
                  f"in {row['seconds']} s", flush=True)

        guard = Guard(lambda: store_bytes(gc), lambda: gc.call("diagnostic::compact", timeout=TIMEOUT),
                      COMPACT_BYTES, MAX_STORE_BYTES, log=compacted, stable=6)

        def receive(g, batch):
            if UPLOAD:
                return ingest_by_file(gc, g, batch, TASK_CLASS or "large", work)
            if TASK_CLASS:
                return gc.call_task("load_api::ingest", [g, batch], TASK_CLASS)
            return gc.call("load_api::ingest", [g, batch], TIMEOUT)

        def ingest(g, batch):
            result = receive(g, batch)
            # between two batches: GreyCat moves the new addresses into its dictionary if their queue is full
            t = time.time()
            slices = settle(lambda: gc.call_task("load_api::settle", [g], TASK_CLASS or "large"))
            if slices:
                print(f"dictionary: {slices + 1} slices tidied in {time.time() - t:.0f} s", flush=True)
            return result

        for n, key in enumerate(todo):
            skip, skip_lines = done_batches([row for row in rows if row.get("file") == key])
            print(f"file {n + 1}/{len(todo)}: {key}, {skip} batches already written ({skip_lines} lines)", flush=True)
            t1 = time.time()

            def checkpoint(handled, key=key):
                save()
                print(f"{key.rsplit('/', 1)[-1]}: {handled} batches, {time.time() - t0:.0f} s since the start", flush=True)
                if guard.over:
                    raise Stop("the storage exceeds LOAD_STORE_LIMIT_GB after compaction")

            try:
                unread = common.Rejects()
                with common.local_copy(s3, key) as local, common.open_local(local, key) as src:
                    totals = load(common.text_lines(src, rejects=unread), graph, ingest, writer, r,
                                  skip=skip, skip_lines=skip_lines, measure=guard.measure, checkpoint=checkpoint,
                                  name=key, stop_on_refusal=STOP_ON_REFUSAL)
            except Stop as e:
                save()
                print(f"stopped: {e}", flush=True)
                return 3
            files.writerow({"file": key, **totals, "seconds": round(time.time() - t1),
                            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")})
            save()
            print(f"file finished: {key} {totals}", flush=True)
            if unread:
                print(f"{key}: lines rejected before sending: {unread}", flush=True)
        if COMPACT_BYTES:
            guard.compact_now()
        save()
    print("all files received", flush=True)
    if INITIAL:
        state = gc.call("load_api::end_load", [graph], 60)
        print(f"end of the initial load: {state['pending']} incoming links to tidy", flush=True)
        new_tidy = not tidy_path.exists()
        t1 = time.time()
        with open(tidy_path, "a", newline="") as tf:
            tidy = csv.DictWriter(tf, fieldnames=TIDY_FIELDS)
            if new_tidy:
                tidy.writeheader()

            def log(row):
                tidy.writerow(row)
                tf.flush()
                s3.upload_file(str(tidy_path), common.BUCKET, f"{results}/{tidy_path.name}")
                print(f"tidying: {row['pending']} pending, {row['tidied']} tidied, "
                      f"{time.time() - t1:.0f} s", flush=True)

            try:
                wait_tidy(lambda: gc.call("load_api::stats", [graph], 120), log)
            except Stop as e:
                print(f"stopped: {e}", flush=True)
                return 3
        print(f"tidying finished in {time.time() - t1:.0f} s", flush=True)
    lost = refused(read_csv(log_path))
    if lost:
        print(f"FAILED: {len(lost)} batches refused by GreyCat, their triples are missing ({', '.join(lost[:5])}). The "
              f"refusal is in the log {log_path.name}, column error. Fix the cause, then remove these rows from the log "
              "to send them again; STOP_ON_REFUSAL=1 stops the load at the first refusal", flush=True)
        return 4
    print("load complete", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
