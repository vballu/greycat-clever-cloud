"""Converts the compressed Turtle files of one Cellar folder into N-Triples, in another folder.

Runs in the automation application. The source folder (SOURCE_PREFIX, for example raw/example/2026-01-01/) is
never modified. Each .ttl.bz2 or .ttl.gz file gives a .nt.gz file in DEST_PREFIX, parsed and rewritten by Oxigraph:
valid N-Triples, terms in canonical form.
A file that declares no prefix is read as one triple per line, the form of most large dumps: a statement spread over
several lines is rejected. It is read in blocks of lines; if a block contains an invalid line, it is read again line
by line and only that line is rejected.
A file that declares prefixes (@prefix) is real Turtle: it is read statement by statement, and its relative IRIs are
resolved against BASE_IRI. An invalid statement is rejected on its own.
BASE_IRI is required and must be an absolute IRI, for example http://example.org/: no dataset is built in as a
default. Missing or malformed, it stops the conversion before the Cellar is read.
A truncated compressed file keeps what precedes the cut, recorded under `interrupted`.
An unreadable file is recorded among the manifest's failures without stopping the others: the conversion then ends
in failure (exit code 1), and the file is converted again on the next run.
manifest.json gives, for each file, the lines read, the triples written and the lines rejected.
rejects.txt keeps the first rejected lines of each file.
A file already in the manifest is not converted again.
"""

import gzip
import itertools
import json
import os
import sys
import tempfile
import time
from multiprocessing import Pool

import common

BLOCK = 20_000
MAX_REJECTS = 100
PEEK = 1000
SUFFIXES = (".ttl.bz2", ".ttl.gz")
# The note written under `interrupted` for a file truncated at its source. It is stored in the manifests already in the
# Cellar, and `must_convert` looks for it there: it stays as it is.
TRUNCATED = "truncated compressed file"


def dest_name(key):
    """The name of the converted file: the same name, with the .nt.gz extension."""
    name = key.rsplit("/", 1)[-1]
    for suffix in SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)] + ".nt.gz"
    raise ValueError(f"unexpected extension: {key}")


def blocks(lines, size=BLOCK):
    block = []
    for line in lines:
        block.append(line)
        if len(block) == size:
            yield block
            block = []
    if block:
        yield block


def parse_turtle(text, base=None):
    from pyoxigraph import RdfFormat, Triple, parse
    quads = parse(input=text.encode(), format=RdfFormat.TURTLE, base_iri=base)
    return [Triple(q.subject, q.predicate, q.object) for q in quads]


def convert_block(block):
    """The triples of a block of lines, and the rejected lines with their reason."""
    try:
        return parse_turtle("\n".join(block)), []
    except (SyntaxError, ValueError):
        pass
    triples, rejected = [], []
    for line in block:
        try:
            triples += parse_turtle(line)
        except (SyntaxError, ValueError) as e:
            rejected.append(f"{str(e)[:120]} | {line[:300]}")
    return triples, rejected


def is_document(block):
    """Real Turtle, with prefixes or a base: to be read statement by statement."""
    return any(is_header(line) for line in block)


def is_header(line):
    return line.lstrip().lower().startswith(("@prefix", "@base", "prefix ", "base "))


def statements(lines, header):
    """Splits a Turtle document into statements: a statement ends on a line that ends with a full stop.
    Prefix and base declarations go to `header` as they are read.
    A wrong split (a full stop at the end of a line inside a long text) gives an invalid statement, which is rejected."""
    current = []
    for line in lines:
        if not current and (not line.strip() or line.lstrip().startswith("#")):
            continue
        if not current and is_header(line):
            header.append(line)
            continue
        current.append(line)
        if line.rstrip().endswith("."):
            yield "\n".join(current)
            current = []
    if current:
        yield "\n".join(current)


def convert_document(lines, out, stats, base, size=BLOCK):
    """Reads a real Turtle document statement by statement, in blocks. If a block contains an invalid statement, it
    is read again statement by statement and only that statement is rejected. Returns the rejected statements."""
    from pyoxigraph import RdfFormat, serialize
    header, samples, count = [], [], [0]

    def counted():
        for line in lines:
            count[0] += 1
            yield line

    for block in blocks(statements(counted(), header), size):
        prefix = "\n".join(header) + "\n"
        try:
            triples, rejected = parse_turtle(prefix + "\n".join(block), base), []
        except (SyntaxError, ValueError):
            triples, rejected = [], []
            for statement in block:
                try:
                    triples += parse_turtle(prefix + statement, base)
                except (SyntaxError, ValueError) as e:
                    rejected.append(f"{str(e)[:120]} | {statement[:300]}")
        serialize(triples, out, format=RdfFormat.N_TRIPLES)
        stats["triples"] += len(triples)
        stats["rejects"] += len(rejected)
        samples += rejected[: MAX_REJECTS - len(samples)]
    stats["lines"] = count[0]
    return samples


def guarded(lines, stats):
    """Yields the lines up to an unexpected end of the compressed file, recorded under `interrupted`."""
    try:
        yield from lines
    except EOFError as e:
        stats["interrupted"] = f"{TRUNCATED}: {e}"[:300]


def convert(lines, out, size=BLOCK, base=None):
    """Writes the triples of the Turtle lines as N-Triples. Returns the counters and the rejected lines.
    The mode is chosen from the first PEEK lines: a document if they hold a prefix or a base. `base` resolves the
    relative IRIs of a document. Without it, relative IRIs cannot be resolved: the statements that need a base are
    rejected, and so is every statement of a document that declares an empty `@base`."""
    from pyoxigraph import RdfFormat, serialize
    stats = {"lines": 0, "triples": 0, "rejects": 0, "mode": "lines"}
    samples = []
    lines = guarded(lines, stats)
    head = list(itertools.islice(lines, PEEK))
    lines = itertools.chain(head, lines)
    if is_document(head):
        stats["mode"] = "document"
        return stats, convert_document(lines, out, stats, base, size)
    for block in blocks(lines, size):
        triples, rejected = convert_block(block)
        serialize(triples, out, format=RdfFormat.N_TRIPLES)
        stats["lines"] += len(block)
        stats["triples"] += len(triples)
        stats["rejects"] += len(rejected)
        samples += rejected[: MAX_REJECTS - len(samples)]
    return stats, samples


def must_convert(entry):
    """A file must be converted if it is not in the manifest, or if its reading stopped on a syntax error.
    A file truncated at its source is not converted again."""
    if entry is None:
        return True
    return "interrupted" in entry and TRUNCATED not in entry["interrupted"]


def convert_in_process(args):
    """Converts one file from the Cellar. Runs in a separate process."""
    key, dest_prefix, base = args
    try:
        return convert_file(key, dest_prefix, base)
    except Exception as e:  # noqa: BLE001, an unreadable file does not stop the others
        return {"source": key, "file": dest_name(key), "error": f"{type(e).__name__}: {e}"[:300]}, []


def base_iri(env):
    """The checked BASE_IRI: surrounding spaces removed, and an absolute IRI. Anything else stops the conversion
    before the Cellar is read: a malformed base would make every statement of a document be rejected, and the file
    would enter the manifest with 0 triples, never to be converted again."""
    from pyoxigraph import NamedNode
    base = env.get("BASE_IRI", "").strip()
    if not base:
        raise SystemExit("BASE_IRI: required, the IRI that resolves the relative IRIs of a Turtle document (for "
                         "example http://example.org/). No dataset is built in as a default.")
    try:
        NamedNode(base)
    except ValueError as e:
        raise SystemExit(f"BASE_IRI: {base!r} is not an absolute IRI ({e}). For example http://example.org/") from None
    return base


def convert_file(key, dest_prefix, base):
    s3 = common.s3_client()
    t0 = time.time()
    name = dest_name(key)
    with common.local_copy(s3, key) as local, tempfile.NamedTemporaryFile(suffix=".nt.gz") as tmp:
        with common.open_local(local, key) as src, gzip.open(tmp.name, "wb", compresslevel=6) as out:
            unread = common.Rejects()
            stats, samples = convert(common.text_lines(src, rejects=unread), out, base=base)
        if unread:
            # a line that is too long or badly encoded is rejected on its own, and reported
            stats["unreadable_lines"] = unread.too_long + unread.misencoded
            samples = [f"lines rejected before parsing: {unread}"] + samples
        stats["bytes"] = os.path.getsize(tmp.name)
        s3.upload_file(tmp.name, common.BUCKET, dest_prefix + name)
    stats.update(source=key, file=name, seconds=round(time.time() - t0, 1))
    return stats, samples


def main():
    source, dest = os.environ["SOURCE_PREFIX"], os.environ["DEST_PREFIX"]
    base = base_iri(os.environ)
    # read before any call: otherwise "four" would end on a traceback, and "0" on a multiprocessing error
    processes = common.number(os.environ, "CONVERT_PROCESSES", 4, 1, 256, whole=True)
    s3 = common.s3_client()
    manifest, rejects = {"source": source, "files": {}}, ""
    # missing: first conversion. Any other error stops the conversion (common.if_present).
    kept = common.if_present(lambda: json.loads(s3.get_object(Bucket=common.BUCKET, Key=dest + "manifest.json")["Body"].read()))
    if kept is not None:
        manifest = kept
        rejects = common.if_present(lambda: s3.get_object(Bucket=common.BUCKET, Key=dest + "rejects.txt")["Body"].read().decode()) or ""
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=common.BUCKET, Prefix=source):
        keys += [(o["Size"], o["Key"]) for o in page.get("Contents", []) if o["Key"].endswith(SUFFIXES)]
    todo = [k for _, k in sorted(keys, reverse=True) if must_convert(manifest["files"].get(dest_name(k)))]
    print(f"{len(todo)} files to convert, {len(manifest['files'])} already done", flush=True)
    t0 = time.time()
    with Pool(processes, maxtasksperchild=1) as pool:
        for stats, samples in pool.imap_unordered(convert_in_process, [(k, dest, base) for k in todo]):
            if "error" in stats:
                manifest.setdefault("failures", {})[stats["file"]] = stats
                print(f"{stats['file']}: failed, {stats['error']}", flush=True)
                continue
            manifest.get("failures", {}).pop(stats["file"], None)
            manifest["files"][stats["file"]] = stats
            for s in samples:
                rejects += f"{stats['file']}: {s}\n"
            files = manifest["files"].values()
            manifest["total"] = {k: sum(f[k] for f in files) for k in ("lines", "triples", "rejects", "bytes")}
            s3.put_object(Bucket=common.BUCKET, Key=dest + "manifest.json",
                          Body=json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True).encode())
            s3.put_object(Bucket=common.BUCKET, Key=dest + "rejects.txt", Body=rejects.encode())
            if "interrupted" in stats:
                print(f"{stats['file']}: reading interrupted, {stats['interrupted']}", flush=True)
            print(f"{stats['file']}: {stats['triples']} triples, {stats['rejects']} rejected, "
                  f"{stats['seconds']} s; {len(manifest['files'])} files in {time.time() - t0:.0f} s",
                  flush=True)
    failed = sorted(manifest.get("failures") or {})
    if failed:
        print(f"FAILED: {len(failed)} unreadable files, not converted: {', '.join(failed[:5])}. The reason is in the "
              "manifest, under failures. Run the conversion again: only these files are converted again", flush=True)
        return 1
    print(f"conversion finished: {manifest.get('total')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
