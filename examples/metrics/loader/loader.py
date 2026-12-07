"""Loads the prepared metrics (the Cellar bucket CELLAR_BUCKET) into a GreyCat, in two steps, and records the writes.

Runs in the loader application, never beside GreyCat.
1. Receive. The loader calls metrics::begin_load. The ndjson.gz files of SOURCE_PREFIX (one series per line) are
   grouped in lots of FILES_PER_LOT files. Each lot is decompressed into a file on the disk of the application,
   uploaded to GreyCat (PUT /files), then imported by a background task on a worker of the class TASK_CLASS
   (metrics::import_file, one transaction). GreyCat writes each series, its points and its key, and queues the series
   for the indexes by class and by application.
2. Tidy. After the last lot, the loader calls metrics::end_load: the background task of GreyCat fills the indexes by
   class and by application. The loader follows that tidying to its end.
The journals (writes.csv, tidying.csv, loader_done.txt) live in results/<TARGET_NAME>/ of the Cellar. They are read
again at start: a file recorded in loader_done.txt is not sent again. A lot sent again after a stop makes no duplicate:
GreyCat finds a series again by its key, and a point by its time.
The loader stops if GreyCat no longer answers after the retries, if a lot is refused, or if the storage goes beyond
MAX_STORE_GB.
"""

import csv
import gzip
import os
import re
import sys
import time
import urllib.error
from pathlib import Path

import common

# The settings go through common.number and common.choice: a badly written value stops the loader here, with its
# name. Without them, FILES_PER_LOT=-1 would make no lot ("reception done", nothing loaded), MAX_STORE_GB=nan would
# never trigger, TASK_CLASS=big would go as it is to GreyCat.
FILES_PER_LOT = common.number(os.environ, "FILES_PER_LOT", 16, 1, 100_000, whole=True)
TASK_CLASS = common.choice(os.environ, "TASK_CLASS", "large", ("small", "medium", "large"))
RETRIES = 3
MAX_STORE_BYTES = int(common.number(os.environ, "MAX_STORE_GB", 0.0, 0, 1_000_000) * 1e9)  # 0: no limit
# Warp 10 exports NaN and Infinity as bare numbers, which the JSON of GreyCat refuses: they become null,
# and GreyCat counts these values as skipped. The prepared data holds none.
NON_FINITE = re.compile(r"(?<=[\[,])(-?Infinity|NaN)(?=[\],])")
FIELDS = ["lot", "files", "series", "points", "skipped", "bytes", "seconds", "status", "error",
          "timestamp", "store_bytes"]
TIDY_FIELDS = ["timestamp", "pending", "tidied", "series"]
JOURNALS = ["writes.csv", "tidying.csv", "loader_done.txt"]


class Stop(Exception):
    """GreyCat no longer answers, refuses a lot, or its storage reaches the limit: the load stops."""


def lots(keys, size=FILES_PER_LOT):
    """Groups the files in lots of `size`."""
    return [keys[i:i + size] for i in range(0, len(keys), size)]


def clean(line):
    """A line of the export, without its line end, non-finite values replaced by null. Empty: None."""
    line = NON_FINITE.sub("null", line.strip())
    return line or None


def build(sources, path):
    """Writes into `path` the lines of several sources, one series per line. `sources` gives, for each file, its
    lines of text. Returns (lines, bytes)."""
    n = 0
    with open(path, "w", encoding="utf-8") as out:
        for lines in sources:
            for line in lines:
                line = clean(line)
                if line:
                    out.write(line)
                    out.write("\n")
                    n += 1
    return n, os.path.getsize(path)


def send_lot(gc, path, task_class=TASK_CLASS):
    """Uploads the file of the lot to GreyCat, has it imported by a background task, then deletes it."""
    name = "import/metrics.ndjson"
    with open(path, "rb") as f:
        target = gc.put_file(name, f, size=os.path.getsize(path))
    try:
        return gc.call_task("metrics::import_file", [target], task_class)
    finally:
        common.forget_file(gc, name)


def send_with_retries(send, sleep=time.sleep):
    """Sends a lot, with retries on a network failure. Returns (status, result, error, seconds).
    Status: ok, refused (HTTP 4xx or task in error, no retry) or failed."""
    err, status = "", "failed"
    t = time.perf_counter()
    for attempt in range(RETRIES):
        t = time.perf_counter()
        try:
            return "ok", send(), "", time.perf_counter() - t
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
        # a pause between two attempts, none after the last: the failure is returned at once
        if attempt < RETRIES - 1:
            sleep(2 ** attempt * 10)
    return status, None, err, time.perf_counter() - t


# what a received lot returns (`IngestResult`, metrics.gcl)
INGEST_FIELDS = {"series": int, "points": int, "skipped": int}


def lot_counts(status, result):
    """The counts of a lot for the journal. A lot that is not "ok" has no result: its cells stay empty, and its status
    says so. An "ok" lot carries its three counts (fail fast: an answer without them would leave empty cells, as a
    failed lot)."""
    if status != "ok":
        return {"series": "", "points": "", "skipped": ""}
    common.fields(result, INGEST_FIELDS, "metrics::import_file", Stop)
    return {"series": result["series"], "points": result["points"], "skipped": result["skipped"]}


def wait_tidy(stats, log, sleep=time.sleep, poll=30, patience=40):
    """Follows the tidying of the indexes by class and by application until no series waits.
    Raises Stop if nothing moves for `patience` readings."""
    last, still = None, 0
    while True:
        s = stats()
        log({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "pending": s["pending"], "tidied": s["tidied"],
             "series": s["series"]})
        if s["pending"] == 0:
            return s
        still = still + 1 if s["pending"] == last else 0
        if still >= patience:
            raise Stop(f"the tidying no longer moves: {s['pending']} series pending")
        last = s["pending"]
        sleep(poll)


def store_bytes(gc):
    """Size of the data of the storage, according to GreyCat (runtime::Runtime::info, permission debug)."""
    return gc.call("runtime::Runtime::info", timeout=60)["disk_data_bytes"]


def main():
    results = common.results_prefix()
    work = Path(os.environ.get("WORK_DIR", "work")).resolve()
    work.mkdir(parents=True, exist_ok=True)
    s3 = common.s3_client()
    csv_path, tidy_path, done_path = (work / n for n in JOURNALS)
    for path in (csv_path, tidy_path, done_path):
        # missing: first load of this installation. Any other error stops the loader (common.if_present).
        common.if_present(lambda path=path: s3.download_file(common.BUCKET, f"{results}/{path.name}", str(path)))
    done = set(done_path.read_text().split()) if done_path.exists() else set()
    first = sum(1 for _ in open(csv_path)) - 1 if csv_path.exists() else 0
    new, new_tidy = not csv_path.exists(), not tidy_path.exists()

    def save():
        for path in (csv_path, tidy_path, done_path):
            if path.exists():
                s3.upload_file(str(path), common.BUCKET, f"{results}/{path.name}")

    gc = common.target()
    state = gc.call("metrics::begin_load", [], 60)
    todo = [k for k in common.keys(s3) if k not in done]
    print(f"{os.environ['TARGET_NAME']}: initial load, {len(todo)} files to receive in lots of "
          f"{FILES_PER_LOT}, {len(done)} already received, {state['series']} series in the store, class {TASK_CLASS}",
          flush=True)
    t0 = time.time()
    lot_path = work / "lot.ndjson"
    with open(csv_path, "a", newline="") as f, open(done_path, "a") as d:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            writer.writeheader()
        for i, group in enumerate(lots(todo), start=max(first, 0)):
            size = store_bytes(gc)
            if MAX_STORE_BYTES and size > MAX_STORE_BYTES:
                save()
                print("stop: the storage reaches MAX_STORE_GB", flush=True)
                return 2

            def lines_of(key):
                body = s3.get_object(Bucket=common.BUCKET, Key=key)["Body"].read()
                return gzip.decompress(body).decode("utf-8").splitlines()

            _, size_bytes = build((lines_of(k) for k in group), lot_path)
            status, result, err, seconds = send_with_retries(lambda: send_lot(gc, lot_path))
            lot_path.unlink(missing_ok=True)
            counts = lot_counts(status, result)
            writer.writerow({"lot": i, "files": len(group), **counts,
                             "bytes": size_bytes, "seconds": f"{seconds:.3f}", "status": status, "error": err,
                             "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "store_bytes": size})
            f.flush()
            if status != "ok":
                save()
                print(f"stop: lot {i} {status} ({err})", flush=True)
                return 3
            d.write("\n".join(group) + "\n")
            d.flush()
            save()
            print(f"lot {i}: {len(group)} files, {counts['series']} series, {counts['points']} points, "
                  f"{seconds:.0f} s; {time.time() - t0:.0f} s since the start", flush=True)
    print("reception done", flush=True)
    state = gc.call("metrics::end_load", [], 60)
    print(f"end of the initial load: {state['pending']} series to tidy", flush=True)
    t1 = time.time()
    with open(tidy_path, "a", newline="") as tf:
        tidy = csv.DictWriter(tf, fieldnames=TIDY_FIELDS)
        if new_tidy:
            tidy.writeheader()

        def log(row):
            tidy.writerow(row)
            tf.flush()
            save()
            print(f"tidying: {row['pending']} pending, {row['tidied']} tidied, {time.time() - t1:.0f} s",
                  flush=True)

        try:
            wait_tidy(lambda: gc.call("metrics::stats", [], 120), log)
        except Stop as e:
            print(f"stop: {e}", flush=True)
            return 3
    print(f"tidying done in {time.time() - t1:.0f} s", flush=True)
    print("load done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
