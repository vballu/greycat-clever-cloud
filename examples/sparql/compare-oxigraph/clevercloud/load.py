"""Loads datasets from Cellar into the Oxigraph store, with the bulk loader of Oxigraph.

OXIGRAPH_LOADS lists what to load, as JSON: [{"graph": "<graph IRI>", "source": "<key>"}, ...]. A source is an
N-Triples file of the bucket OXIGRAPH_LOAD_BUCKET (.nt, or .nt.gz), or a prefix that ends with "/": every .nt and
.nt.gz file under it is loaded, from the smallest to the largest. Each source goes into the named graph of its entry.

Each file is copied to the disk of the instance, decompressed on the fly and passed to `oxigraph load`. The journal
<store>.loads.csv, next to the store, keeps one line per loaded file: it is read at every start, and a file already
loaded is never loaded again. With --optimize, the store is optimised (`oxigraph optimize`) after a run that loaded
at least one file. Each `oxigraph load` and the `oxigraph optimize` are stopped after OXIGRAPH_LOAD_STEP_SECONDS
(load.step_hours of the module, required): a loader that hangs stops the start, instead of holding it while the
placeholder answers the platform.

The linked Cellar add-on gives the address and keys (CELLAR_ADDON_HOST, CELLAR_ADDON_KEY_ID, CELLAR_ADDON_KEY_SECRET).
OXIGRAPH_BIN is the Oxigraph binary.

Usage: python load.py <store directory> [--optimize]
"""

import csv
import gzip
import json
import os
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from pathlib import Path

FIELDS = ["graph", "file", "bytes", "seconds", "store_bytes", "time"]
IRI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|\\^`]+")


def plan(text):
    """The loads asked for: a list of (graph, source). Empty or badly written: stop, nothing would be loaded."""
    try:
        entries = json.loads(text or "")
    except ValueError:
        raise ValueError("OXIGRAPH_LOADS is not JSON: [{\"graph\": \"<IRI>\", \"source\": \"<key>\"}, ...]") from None
    if not isinstance(entries, list) or not entries:
        raise ValueError("OXIGRAPH_LOADS is empty: it lists at least one {\"graph\", \"source\"}")
    pairs = []
    for entry in entries:
        graph = entry.get("graph") if isinstance(entry, dict) else None
        source = entry.get("source") if isinstance(entry, dict) else None
        if not isinstance(graph, str) or not IRI.fullmatch(graph):
            raise ValueError(f"load entry without a graph IRI: {entry!r}")
        if not isinstance(source, str) or not source.strip() or source.startswith("/"):
            raise ValueError(f"load entry without a source key: {entry!r}")
        pairs.append((graph, source))
    return pairs


def files(listing, source):
    """The files of a source, from the smallest to the largest. listing(prefix) yields (key, size)."""
    if not source.endswith("/"):
        return [source]
    found = [(size, key) for key, size in listing(source) if key.endswith((".nt", ".nt.gz"))]
    if not found:
        # a mistyped prefix would load nothing, silently
        raise ValueError(f"no .nt or .nt.gz file under {source} in the bucket")
    return [key for _, key in sorted(found)]


def done(rows):
    """The (graph, file) pairs already loaded, from the journal."""
    return {(r["graph"], r["file"]) for r in rows}


def load(binary, store, graph, path, key, seconds, run=subprocess.run):
    """Loads one file into a named graph. A .gz file is decompressed on the fly into the loader. Past `seconds`, the
    loader is killed: the copy into it ends too, even when the loader had stopped reading."""
    command = [binary, "load", "--location", str(store), "--format", "nt", "--graph", graph]
    opener = gzip.open if key.endswith(".gz") else open
    with opener(path, "rb") as source:
        process = subprocess.Popen(command, stdin=subprocess.PIPE) if run is subprocess.run else run(command)  # nosec B603
        expired = threading.Event()

        def stop():
            expired.set()
            process.kill()

        timer = threading.Timer(seconds, stop)
        timer.daemon = True
        timer.start()
        cut = False
        try:
            try:
                shutil.copyfileobj(source, process.stdin, 1 << 20)
            except BrokenPipeError:
                cut = True  # the loader stopped reading: killed, or ended on its own
            finally:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    cut = True
            code = process.wait()
        finally:
            timer.cancel()
    if expired.is_set():
        raise RuntimeError(f"oxigraph load did not finish {key} in {seconds} s (OXIGRAPH_LOAD_STEP_SECONDS): stopped")
    if code != 0 or cut:
        raise RuntimeError(f"oxigraph load failed on {key}")


def optimize(binary, store, seconds, run=subprocess.run):
    try:
        done = run([binary, "optimize", "--location", str(store)], timeout=seconds)  # nosec B603
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"oxigraph optimize did not finish in {seconds} s (OXIGRAPH_LOAD_STEP_SECONDS): "
                           "stopped") from None
    if done.returncode != 0:
        raise RuntimeError("oxigraph optimize failed")


def step_seconds(env):
    """OXIGRAPH_LOAD_STEP_SECONDS, a whole number of seconds above 0. Required: the module always sets it
    (load.step_hours), and the script has no value of its own."""
    raw = str(env.get("OXIGRAPH_LOAD_STEP_SECONDS", "") or "").strip()
    if not raw:
        raise ValueError("OXIGRAPH_LOAD_STEP_SECONDS is not set: load.step_hours of the module")
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise ValueError(f"OXIGRAPH_LOAD_STEP_SECONDS is a whole number of seconds above 0, got {raw!r}")
    return int(raw)


def retried(action, tries=6, wait=30, sleep=time.sleep, log=print):
    """Runs an action again when it fails, at most `tries` times: Cellar sometimes answers 503 for a short while.
    Each failure is logged; the last one is raised."""
    for attempt in range(1, tries + 1):
        try:
            return action()
        except Exception as error:  # noqa: BLE001, any transfer error is retried, within the bound
            if attempt == tries:
                raise
            log(f"attempt {attempt} failed ({str(error)[:120]}), next attempt in {wait} s")
            sleep(wait)


def bucket(env):
    """The bucket of the datasets (OXIGRAPH_LOAD_BUCKET): required, with no default value."""
    value = env.get("OXIGRAPH_LOAD_BUCKET", "").strip()
    if not value:
        raise ValueError("OXIGRAPH_LOAD_BUCKET is not set: the bucket that holds the datasets")
    return value


def journal_path(store):
    return Path(f"{Path(store)}.loads.csv")


def read_journal(path):
    """The lines of the journal; none when it does not exist yet. Any other error is raised: an unreadable journal
    taken for an absent one would load everything again."""
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def write_journal(path, rows):
    """Replaces the journal at once: a new file, then a rename."""
    part = path.with_name(path.name + ".part")
    with open(part, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(part, path)


def store_bytes(store):
    return sum(f.stat().st_size for f in Path(store).rglob("*") if f.is_file())


def s3_client(env):
    import boto3
    from botocore.config import Config
    for name in ("CELLAR_ADDON_HOST", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET"):
        if not env.get(name):
            raise ValueError(f"{name} is not set: no Cellar add-on is linked to the application")
    return boto3.client("s3", endpoint_url=f"https://{env['CELLAR_ADDON_HOST']}",
                        aws_access_key_id=env["CELLAR_ADDON_KEY_ID"],
                        aws_secret_access_key=env["CELLAR_ADDON_KEY_SECRET"],
                        # Cellar sometimes answers 503 for a short while: boto3 retries by itself, 10 attempts at
                        # most, in adaptive mode.
                        config=Config(request_checksum_calculation="when_required",
                                      response_checksum_validation="when_required",
                                      retries={"max_attempts": 10, "mode": "adaptive"}))


def main(store, optimize_after, env=os.environ, client=s3_client):
    loads = plan(env.get("OXIGRAPH_LOADS", ""))  # read before any file: an empty plan stops here
    cellar = bucket(env)
    binary = env.get("OXIGRAPH_BIN") or "oxigraph"
    seconds = step_seconds(env)
    s3 = client(env)
    journal = journal_path(store)
    rows = read_journal(journal)

    def listing(prefix):
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=cellar, Prefix=prefix):
            for item in page.get("Contents", []):
                yield item["Key"], item["Size"]

    started_all, loaded = time.time(), 0
    for graph, source in loads:
        for key in files(listing, source):
            if (graph, key) in done(rows):
                continue
            with tempfile.NamedTemporaryFile(suffix="-" + key.rsplit("/", 1)[-1]) as copy:
                retried(lambda: s3.download_file(cellar, key, copy.name))
                size, started = os.path.getsize(copy.name), time.time()
                load(binary, store, graph, copy.name, key, seconds)
            loaded += 1
            rows.append({"graph": graph, "file": key, "bytes": size, "seconds": round(time.time() - started, 1),
                         "store_bytes": store_bytes(store), "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            write_journal(journal, rows)
            print(f"load: {key} into <{graph}>, {rows[-1]['seconds']} s; store {rows[-1]['store_bytes'] / 1e9:.1f} GB; "
                  f"{time.time() - started_all:.0f} s since the start", flush=True)
    if loaded and optimize_after:
        started = time.time()
        optimize(binary, store, seconds)
        print(f"load: store optimised in {time.time() - started:.0f} s", flush=True)
    print(f"load: done, {loaded} new files, {len(rows)} files in the journal, {time.time() - started_all:.0f} s",
          flush=True)
    return loaded


if __name__ == "__main__":
    arguments = sys.argv[1:]
    if len(arguments) not in (1, 2) or (len(arguments) == 2 and arguments[1] != "--optimize"):
        sys.exit("Usage: python load.py <store directory> [--optimize]")
    try:
        main(arguments[0], len(arguments) == 2)
    except (ValueError, RuntimeError) as error:  # a settings or load error: its message, without a trace
        sys.exit(f"load: STOPPED: {error}")
