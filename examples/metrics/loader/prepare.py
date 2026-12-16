"""Prepares the raw extraction of the metrics for a load series by series.

Input: SOURCE_PREFIX of the Cellar, required (one Warp 10 series per line, the same series coming back on several lines
and several files, with duplicate points), such as the raw extraction of tools/metrics-extract, raw-metrics/<hours>h-<end>/.
Output: PREPARE_PREFIX, required (such as series-metrics/<hours>h-<end>/), where each series holds on a single line,
with all its points sorted by time, without duplicates and without empty value or NaN.
The series are spread over PARTS files by their key, and sorted by key in each file.
A manifest (manifest.json) gives the totals.

Two passes, to fit in memory: the first puts each line in a part by its key (gzip files on the local disk of the
loader application), the second merges each part.
The loader then reads this folder (its SOURCE_PREFIX).
"""

import gzip
import hashlib
import json
import math
import os
import shutil
import sys
from pathlib import Path

import common

# PARTS=-1 would make no part (nothing uploaded, preparation "done"), PARTS=0 would exit on a division
PARTS = common.number(os.environ, "PARTS", 256, 1, 100_000, whole=True)


def key(c, labels):
    """The same key as Metrics::key in GreyCat: the class, then the labels sorted by name."""
    return c + "{" + ",".join(f"{k}={labels[k]}" for k in sorted(labels)) + "}"


def part_of(k, parts=PARTS):
    """The part of a series, stable from one run to the next."""
    return int.from_bytes(hashlib.blake2b(k.encode(), digest_size=8).digest(), "big") % parts


def kept(v):
    """GreyCat skips the empty, NaN and infinite values: they are not kept."""
    if v is None:
        return False
    if isinstance(v, float) and not math.isfinite(v):
        return False
    return isinstance(v, (bool, int, float, str))


def merge(lines):
    """Merges the lines of a part: one entry per series, unique points sorted by time.

    Returns (series sorted by key, counters). For a repeated time, the last value read wins, as in GreyCat.
    """
    series, stats = {}, {"lines": 0, "points_read": 0, "skipped": 0}
    for line in lines:
        if not line.strip():
            continue
        d = json.loads(line)
        stats["lines"] += 1
        k = key(d["c"], d["l"])
        s = series.setdefault(k, {"c": d["c"], "l": d["l"], "a": d.get("a", {}), "v": {}})
        for p in d["v"]:
            stats["points_read"] += 1
            if kept(p[-1]):
                s["v"][int(p[0])] = p[-1]
            else:
                stats["skipped"] += 1
    out = []
    for k in sorted(series):
        s = series[k]
        out.append({"c": s["c"], "l": s["l"], "a": s["a"], "v": [[t, s["v"][t]] for t in sorted(s["v"])]})
    stats["series"] = len(out)
    stats["points"] = sum(len(s["v"]) for s in out)
    return out, stats


def split(s3, names, work, parts=PARTS):
    """Pass 1: each line of the extraction goes to its part, on the local disk."""
    files = [gzip.open(work / f"part-{i:03d}.ndjson.gz", "wt", encoding="utf-8") for i in range(parts)]
    try:
        for n, name in enumerate(names):
            raw = s3.get_object(Bucket=common.BUCKET, Key=name)["Body"].read()
            for line in gzip.decompress(raw).decode("utf-8").splitlines():
                if line.strip():
                    d = json.loads(line)
                    files[part_of(key(d["c"], d["l"]), parts)].write(line + "\n")
            if n % 500 == 499:
                print(f"pass 1: {n + 1}/{len(names)} files", flush=True)
    finally:
        for f in files:
            f.close()


def main():
    # the settings specific to the installation are read before any work
    bucket, source, prefix = common.BUCKET, common.SOURCE_PREFIX, common.required("PREPARE_PREFIX")
    s3 = common.s3_client()
    work = Path(os.environ.get("WORK_DIR", "work")).resolve() / "prepare"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    names = common.keys(s3, bucket, source)
    if not names:
        # a badly written folder would give a manifest of zeros and "preparation done"
        raise SystemExit(f"no .ndjson.gz file under {source} in the bucket {bucket}: is SOURCE_PREFIX right?")
    print(f"{len(names)} raw files, {PARTS} parts", flush=True)
    split(s3, names, work)
    totals = {"lines": 0, "points_read": 0, "skipped": 0, "series": 0, "points": 0}
    for i in range(PARTS):
        src = work / f"part-{i:03d}.ndjson.gz"
        with gzip.open(src, "rt", encoding="utf-8") as f:
            series, stats = merge(f)
        src.unlink()
        dst = work / f"series-{i:03d}.ndjson.gz"
        with gzip.open(dst, "wt", encoding="utf-8") as f:
            for s in series:
                f.write(json.dumps(s, separators=(",", ":"), ensure_ascii=False) + "\n")
        s3.upload_file(str(dst), bucket, f"{prefix}{dst.name}")
        dst.unlink()
        for k in totals:
            totals[k] += stats[k]
        if i % 32 == 31:
            print(f"pass 2: {i + 1}/{PARTS} parts, {totals}", flush=True)
    totals["duplicates"] = totals["points_read"] - totals["skipped"] - totals["points"]
    manifest = {"source": source, "parts": PARTS, **totals}
    s3.put_object(Bucket=bucket, Key=f"{prefix}manifest.json",
                  Body=json.dumps(manifest, indent=1).encode())
    print(f"preparation done: {json.dumps(manifest)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
