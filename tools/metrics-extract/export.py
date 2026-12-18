"""Extraction of the Warp 10 measures to Cellar, by requests of bounded size.

1. List of the active series (class, app_id) of each organisation, or of the applications that its entry of
   [applications] lists: FIND, without values.
2. Grouping in requests of at most BUDGET_POINTS estimated points. The estimate counts, for each series, the points
   per hour that the organisation's entry of [points_per_series_hour] gives, POINTS_PER_SERIES_HOUR without one: a
   series of a short-lived application holds a few points over the whole window, and a default made for applications
   that run all the time would plan thousands of nearly empty requests. A plan is resumed only with the rate it was
   made with: another rate in the file stops the extraction before any request. A request that holds more than
   planned fails on a Warp 10 limit, a timeout or an answer beyond MAX_FETCH_BYTES, and is halved (step 4).
3. One FETCH request at a time, a pause between two; the result (Warp 10 JSON, one series per line) is written
   compressed to a local file that its owner alone can read, sent to the Cellar under
   raw-metrics/<hours>h-<end>/<scope>/, and the file is removed, whether the request succeeded or not. <scope> is the
   organisation, followed by a digest of its applications when a list is given (inventory.scope_key).
4. A request that fails on a limit or a timeout is halved and run again.
   The journal (journal.csv) lets an interrupted extraction resume.
5. A failed request, or a prefix set aside in the list of the series, is noted without stopping the rest: the
   extraction then ends in failure (code 1). The prefixes set aside are kept beside the plan: a resumed plan still
   says so.
The raw extraction is then prepared by the loader application of the metrics example
(examples/metrics/loader/prepare.py, TASK=prepare): one line per series,
its points sorted, without duplicates; the loader loads the prepared folder.

Usage: export.py [--complement [--prefix P]] CELLAR_ADDON BUCKET HOURS END_EPOCH_S [ORG...]
  --complement: reads the list of the series again and only extracts the pairs missing from the existing plan.
  --complement --prefix P: the same, limited to the classes that start with P (letters, digits, '-', '_', '.').
Settings: WARP10_URL (see inventory.py); EXPORT_DIR, the local folder of the plans and of the journal (by default
work/metrics-export at the root of the repository, ignored by git).
The Cellar credentials come from `clever addon env CELLAR_ADDON`, never from the disk or the screen.
"""

import csv
import fcntl
import gzip
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import inventory
from inventory import (any_of, child_selectors, class_selector, error_message, exact_selector,
                       is_limit_error, mask_token)

BUDGET_POINTS = 500_000
POINTS_PER_SERIES_HOUR = 60  # a series of an application that runs all the time holds 40 to 65 points per hour
FETCH_TIMEOUT = 120
# A FETCH answer of BUDGET_POINTS points takes about 15 MB. Beyond about four times that, the request held far more
# than planned (a rate of [points_per_series_hour] set too low): reading it whole could exhaust the workstation's
# memory, so it is cut there and halved like a Warp 10 limit. Each halving that still overflows reads this size again
# for each piece from the Warp 10 shared by every customer: a low cap keeps that waste small.
MAX_FETCH_BYTES = 64 * 1024 * 1024
# The list of the series (FIND, step 1) has no budget: one [class, app_id] pair per series, and an organisation can
# hold millions of series. Beyond this size the list is split by class prefix, as for a Warp 10 limit.
MAX_FIND_BYTES = 256 * 1024 * 1024
MAX_CLASSES = 100  # beyond, the regular expression of the classes slows the search down a lot
HOUR_US = 3_600_000_000
RAW_ROOT = "raw-metrics"


@dataclass(frozen=True)
class Request:
    org: str                  # the scope read: the organisation, or the organisation and the digest of its list
    classes: tuple            # exact classes
    apps: tuple = ()          # empty: all the applications
    start_us: int = 0         # window [start, end[
    end_us: int = 0
    series: int = 0           # estimated active series
    ident: str = field(default="", compare=False)
    per_series_hour: float = POINTS_PER_SERIES_HOUR  # points a series holds per hour on average over the window

    def points(self) -> int:
        hours = (self.end_us - self.start_us) / HOUR_US
        return int(self.series * hours * self.per_series_hour)


# --- 1. Active series --------------------------------------------------------

def active_find_script(token: str, selector: str, start_us: int, app_selector: str = None) -> str:
    """Series active since the start of the window minus one day, whatever the day the extraction runs (the same
    margin as FETCH)."""
    labels = f"'app_id' '{app_selector}' " if app_selector else ""
    return (f"{{ 'token' '{token}' 'class' '{selector}' 'labels' {{ {labels}}} "
            f"'active.after' {start_us} 1 d - }} FIND "
            "<% DROP DUP NAME SWAP LABELS 'app_id' GET 2 ->LIST %> LMAP\n")


MAX_PREFIX = 3        # beyond, a prefix that is too slow is noted and set aside
MAX_PREFIX_LIMIT = 5  # for a limit of operations, the split goes further
MAX_APP_PREFIX = 12   # then split by app_id ("app_" is common to all: it must go beyond)


def is_timeout(err: Exception) -> bool:
    return "timed out" in error_message(err)


def active_pairs(token: str, run, start_us: int, log=print, root: str = "", apps: list = None) -> tuple:
    """Returns ([class, app_id] of the active series, prefixes set aside).

    A limit or a timeout splits by class prefix; a prefix that fails otherwise, or too long, is noted without
    stopping the rest. A limit of operations still reached at MAX_PREFIX_LIMIT letters splits the same class prefix
    by app_id prefix (classes that all start alike, such as prometheus.*), or, with a list of applications, by halves
    of that list: an app_id prefix would reach applications outside it.
    """
    missed = []
    scope = any_of(apps) if apps else None

    def split_by_app(prefix, selector, app_prefix):
        """The same classes, split by app_id prefix, without gap or overlap."""
        log(f"  prefix '{prefix}' app_id '{app_prefix}' too large, split by app_id")
        if app_prefix:  # app_id exactly equal to the prefix
            pairs = find_apps(prefix, selector, app_prefix, exact_selector(app_prefix), final=True)
        else:  # series without app_id, once only
            pairs = find_apps(prefix, selector, "", "~^$", final=True)
        for child, sel in child_selectors(app_prefix):
            time.sleep(inventory.PAUSE_SECONDS)
            pairs += find_apps(prefix, selector, child, sel, final=child is None)
        return pairs

    def find_apps(prefix, selector, app_prefix, app_sel, final=False):
        try:
            return inventory.parse_exec_response(run(active_find_script(token, selector, start_us, app_sel)))
        except Exception as e:
            msg = mask_token(error_message(e), token)[:200]
            if final or not is_limit_error(e) or len(app_prefix) >= MAX_APP_PREFIX:
                where = f"{prefix} app_id {app_prefix if app_prefix is not None else '(rest)'}"
                log(f"  prefix '{where}' set aside: {msg}")
                missed.append((where, msg))
                return []
            return split_by_app(prefix, selector, app_prefix)

    def split_by_list(prefix, selector, part):
        """The same classes, for each half of the list of applications in turn, down to one application."""
        try:
            return inventory.parse_exec_response(run(active_find_script(token, selector, start_us, any_of(part))))
        except Exception as e:
            msg = mask_token(error_message(e), token)[:200]
            if not is_limit_error(e) or len(part) == 1:
                where = f"{prefix} app_id {' '.join(part)}" if len(part) == 1 else prefix
                log(f"  prefix '{where}' set aside: {msg}")
                missed.append((where, msg))
                return []
        log(f"  prefix '{prefix}' too large for {len(part)} applications, split of the list")
        pairs = []
        for half in (part[:len(part) // 2], part[len(part) // 2:]):
            time.sleep(inventory.PAUSE_SECONDS)
            pairs += split_by_list(prefix, selector, half)
        return pairs

    def find(prefix, selector, leaf=False):
        """`leaf`: a selector that a class prefix no longer splits, the rest of a prefix (a character outside
        SPLIT_CHARS) or the class exactly equal to it: too large, it goes to the split by application."""
        try:
            return inventory.parse_exec_response(run(active_find_script(token, selector, start_us, scope)))
        except Exception as e:
            msg = mask_token(error_message(e), token)[:200]
            deepest = 0 if leaf else MAX_PREFIX_LIMIT if is_limit_error(e) else MAX_PREFIX
            if is_limit_error(e) and len(prefix) >= deepest:
                if apps:
                    pairs = []
                    for half in (apps[:len(apps) // 2], apps[len(apps) // 2:]):
                        if half:
                            time.sleep(inventory.PAUSE_SECONDS)
                            pairs += split_by_list(prefix, selector, half)
                    return pairs
                return split_by_app(prefix, selector, "")
            if not (is_limit_error(e) or is_timeout(e)) or len(prefix) >= deepest:
                log(f"  prefix '{prefix}' set aside: {msg}")
                missed.append((prefix, msg))
                return []
            log(f"  prefix '{prefix}' too large or too slow, split")
            pairs = []
            if prefix:  # the class exactly equal to the prefix: no longer split by prefix, by application if too large
                pairs += find(prefix, exact_selector(prefix), leaf=True)
            for child, sel in child_selectors(prefix):
                time.sleep(inventory.PAUSE_SECONDS)
                pairs += find(child, sel) if child is not None else find(f"{prefix}(rest)", sel, leaf=True)
            return pairs
    return find(root, class_selector(root)), missed


# --- 2. Plan of the requests -------------------------------------------------

def plan(org: str, pairs: list, start_us: int, end_us: int, budget: int = BUDGET_POINTS, apps: tuple = (),
         per_series_hour: float = POINTS_PER_SERIES_HOUR) -> list:
    """`apps`: the list of applications read, empty for all: a request for whole classes keeps to it.
    `per_series_hour`: the points a series holds per hour on average over the window."""
    hours = (end_us - start_us) / HOUR_US
    per_series = hours * per_series_hour
    by_class = {}
    for c, a in pairs:
        by_class.setdefault(c, []).append(a)
    requests, batch, batch_series = [], [], 0

    def flush():
        nonlocal batch, batch_series
        if batch:
            requests.append(Request(org, tuple(batch), tuple(apps), start_us, end_us, batch_series,
                                    per_series_hour=per_series_hour))
        batch, batch_series = [], 0

    for c in sorted(by_class):
        n = len(by_class[c])
        if n * per_series > budget:
            requests.extend(split_class(org, c, by_class[c], start_us, end_us, budget, per_series_hour))
            continue
        if (batch_series + n) * per_series > budget or len(batch) >= MAX_CLASSES:
            flush()
        batch.append(c)
        batch_series += n
    flush()
    return [replace(r, ident=f"{i:06d}") for i, r in enumerate(requests)]


def split_class(org, c, apps, start_us, end_us, budget, per_series_hour=POINTS_PER_SERIES_HOUR):
    """A class that is too large: groups of applications, then shorter windows."""
    per_series = (end_us - start_us) / HOUR_US * per_series_hour
    counts = {}
    for a in apps:
        counts[a] = counts.get(a, 0) + 1

    def request(chosen, n):
        return Request(org, (c,), chosen, start_us, end_us, n, per_series_hour=per_series_hour)

    out, group, group_series = [], [], 0
    for a in sorted(counts, key=lambda x: (x is None, x or "")):
        n = counts[a]
        if a is None:  # series without app_id: no selection by label, the whole class
            continue
        if n * per_series > budget:
            out.extend(split_time(request((a,), n), budget))
            continue
        if (group_series + n) * per_series > budget:
            out.append(request(tuple(group), group_series))
            group, group_series = [], 0
        group.append(a)
        group_series += n
    if group:
        out.append(request(tuple(group), group_series))
    if None in counts:
        out.append(request(("",), counts[None]))
    return out


def split_time(r: Request, budget: int) -> list:
    if r.points() <= budget or r.end_us - r.start_us <= 60_000_000:
        return [r]
    mid = r.start_us + (r.end_us - r.start_us) // 2
    return split_time(replace(r, end_us=mid), budget) + split_time(replace(r, start_us=mid), budget)


def halve(r: Request) -> list:
    """Halves a request after a failure: classes, then applications, then time."""
    if len(r.classes) > 1:
        k = len(r.classes) // 2
        return [replace(r, classes=r.classes[:k], series=r.series // 2, ident=r.ident + "a"),
                replace(r, classes=r.classes[k:], series=r.series - r.series // 2, ident=r.ident + "b")]
    if len(r.apps) > 1:
        k = len(r.apps) // 2
        return [replace(r, apps=r.apps[:k], series=r.series // 2, ident=r.ident + "a"),
                replace(r, apps=r.apps[k:], series=r.series - r.series // 2, ident=r.ident + "b")]
    if r.end_us - r.start_us > 60_000_000:
        mid = r.start_us + (r.end_us - r.start_us) // 2
        return [replace(r, end_us=mid, ident=r.ident + "a"), replace(r, start_us=mid, ident=r.ident + "b")]
    return []


# --- 3. Reading the points ---------------------------------------------------

def fetch_script(token: str, r: Request) -> str:
    labels = ""
    if r.apps == ("",):
        labels = "'app_id' '~^$' "  # series without app_id
    elif r.apps:
        labels = f"'app_id' '{any_of(r.apps)}' "
    return (f"{{ 'token' '{token}' 'class' '{any_of(r.classes)}' 'labels' {{ {labels}}} "
            f"'end' {r.end_us - 1} 'timespan' {r.end_us - r.start_us} "  # ]end-timespan, end] = [start, end[
            # coarse activity tracking: the margin of one day keeps every series of the window
            f"'active.after' {r.start_us} 1 d - }} FETCH\n")


def write_ndjson_gz(body: str, path: Path) -> tuple:
    """One series per line, in a file that its owner alone can read: it holds the points of a real organisation.
    Returns (series, points)."""
    gts_list = inventory.parse_exec_response(body)
    points = 0
    path.unlink(missing_ok=True)  # a file left by a stopped run would keep its mode: the file is created anew
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as raw, \
            gzip.open(raw, "wt", encoding="utf-8") as f:
        for g in gts_list:
            points += len(g.get("v", []))
            f.write(json.dumps(g, separators=(",", ":")) + "\n")
    return len(gts_list), points


JOURNAL_FIELDS = ["request", "scope", "classes", "apps", "start_us", "end_us",
                  "series", "points", "seconds", "status", "error"]


def save_plan(requests: list, path: Path) -> None:
    path.write_text(json.dumps([r.__dict__ for r in requests]))


def load_plan(path: Path) -> list:
    return [Request(**{**d, "classes": tuple(d["classes"]), "apps": tuple(d["apps"])})
            for d in json.loads(path.read_text())]


def covers(r: Request, c: str, app) -> bool:
    """Does request r extract the series (c, app)? app None: the series without app_id."""
    if c not in r.classes:
        return False
    return not r.apps or (app or "") in r.apps


def complement_plan(org: str, pairs: list, existing: list, start_us: int, end_us: int, apps: tuple = (),
                    per_series_hour: float = POINTS_PER_SERIES_HOUR) -> list:
    """Requests for the pairs (class, app) that no request of the existing plan extracts."""
    index = {}
    for r in existing:
        for c in r.classes:
            index.setdefault(c, []).append(r)
    missing = [[c, a] for c, a in pairs if not any(covers(r, c, a) for r in index.get(c, []))]
    return [replace(r, ident=f"c{r.ident}")
            for r in plan(org, missing, start_us, end_us, apps=apps, per_series_hour=per_series_hour)]


def pending(requests: list, done: set) -> list:
    """Requests to run again: a request split during an earlier pass is only run again for its pieces that did not
    succeed (the split is deterministic)."""
    out = []
    for r in requests:
        if (r.org, r.ident) in done:
            continue
        if any(o == r.org and i.startswith(r.ident) and i != r.ident for o, i in done):
            out.extend(pending(halve(r), done))
        else:
            out.append(r)
    return out


NETWORK_WAIT = 60        # seconds between two attempts during a network cut
NETWORK_MAX_WAITS = 60   # beyond (one hour), the request is noted as failed


def is_network_error(err: Exception) -> bool:
    """A cut on the network side (name not found, connection lost), not an answer of Warp 10."""
    import http.client
    import urllib.error
    if isinstance(err, urllib.error.HTTPError) or is_timeout(err):
        return False
    return isinstance(err, (urllib.error.URLError, ConnectionError, http.client.IncompleteRead))


def done_requests(journal: Path) -> set:
    if not journal.exists():
        return set()
    with open(journal) as f:
        return {(row["scope"], row["request"]) for row in csv.DictReader(f) if row["status"] == "ok"}


def run_requests(token, requests, run, store, journal: Path, tmp: Path, log=print):
    """Runs the requests; store(path, key) uploads the file. Returns (ok, failed)."""
    done = done_requests(journal)
    queue = pending(requests, done)
    ok = failed = waits = 0
    with open(journal, "a", newline="") as jf:
        w = csv.DictWriter(jf, JOURNAL_FIELDS)
        write_header_once(jf, w)
        first = True
        while queue:
            r = queue.pop(0)
            if not first:
                time.sleep(inventory.PAUSE_SECONDS)
            first = False
            row = {"request": r.ident, "scope": r.org, "classes": len(r.classes),
                   "apps": len(r.apps), "start_us": r.start_us, "end_us": r.end_us}
            t = time.time()
            # identifiers restart at 000000 for each scope: the scope keeps the files of two extractions apart
            path = tmp / f"{r.org}-{r.ident}.ndjson.gz"
            try:
                body = run(fetch_script(token, r))
                series, points = write_ndjson_gz(body, path)
                store(path, f"{r.org}/{r.ident}.ndjson.gz")
                row.update(series=series, points=points, status="ok")
                ok += 1
                waits = 0
            except Exception as e:
                msg = mask_token(error_message(e), token)[:200]
                if is_network_error(e) and waits < NETWORK_MAX_WAITS:
                    waits += 1
                    log(f"  network cut ({msg}), new attempt in {NETWORK_WAIT} s")
                    time.sleep(NETWORK_WAIT)
                    queue.insert(0, r)
                    continue
                parts = halve(r) if (is_limit_error(e) or "timed out" in msg) else []
                row.update(status="split" if parts else "failed", error=msg)
                queue[:0] = parts
                if not parts:
                    failed += 1
                    log(f"  failed {r.ident}: {msg}")
            finally:
                path.unlink(missing_ok=True)
            row["seconds"] = f"{time.time() - t:.1f}"
            w.writerow(row)
            jf.flush()
    return ok, failed


REPOSITORY = Path(__file__).resolve().parents[2]


def export_dir(env=os.environ):
    """The local folder of the plans and of the journal: EXPORT_DIR, else work/metrics-export of the repository,
    ignored by git."""
    chosen = str(env.get("EXPORT_DIR", "") or "").strip()
    return Path(chosen).expanduser() if chosen else REPOSITORY / "work" / "metrics-export"


def raw_prefix(hours: int, end_s: int) -> str:
    """The folder of the raw extraction in the bucket, the SOURCE_PREFIX of the preparation."""
    return f"{RAW_ROOT}/{hours}h-{end_s}/"


def cellar_env(addon, run=subprocess.run):
    """The Cellar credentials, read in the output of `clever addon env`, whose values are in quotes. They stay in
    memory: neither written nor shown. Bounded: an API that stops answering fails here instead of holding the
    extraction."""
    out = run(["clever", "addon", "env", addon], capture_output=True, text=True, check=True, timeout=120).stdout
    env = {}
    for line in out.splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            env[name.strip()] = value.strip().strip('"')
    return env


def cellar_client(env):
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=f"https://{env['CELLAR_ADDON_HOST']}",
                        aws_access_key_id=env["CELLAR_ADDON_KEY_ID"],
                        aws_secret_access_key=env["CELLAR_ADDON_KEY_SECRET"],
                        # Cellar refuses the automatic checksums of recent boto3 versions. It sometimes answers
                        # "503 Service Unavailable" for a short while: boto3 retries by itself, 10 attempts at most,
                        # in adaptive mode (as extensions/sparql/sources/cellar_upload.py).
                        config=Config(request_checksum_calculation="when_required",
                                      response_checksum_validation="when_required",
                                      retries={"max_attempts": 10, "mode": "adaptive"}))


def write_header_once(jf, w):
    """Extractions of other organisations may share the journal: the first one alone writes the header. The size
    comes from the file, under the lock: the offset of a file opened in append mode stays where it was at opening."""
    fcntl.flock(jf, fcntl.LOCK_EX)
    try:
        if os.fstat(jf.fileno()).st_size == 0:
            w.writeheader()
            jf.flush()
    finally:
        fcntl.flock(jf, fcntl.LOCK_UN)


def ensure_bucket(s3, bucket):
    """Creates the bucket when it does not exist yet, as extensions/sparql/sources/cellar_upload.py does. Another
    extraction started at the same time may create it first: that is no failure."""
    if bucket not in {b["Name"] for b in s3.list_buckets().get("Buckets", [])}:
        try:
            s3.create_bucket(Bucket=bucket)
        except Exception as e:
            # a network error of botocore holds response = None
            if ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code") != "BucketAlreadyOwnedByYou":
                raise


def main(addon, bucket, hours, end_s, orgs, names, complement=False, root="", apps=None, rates=None):
    """`orgs`: identifiers to extract; `names`: {identifier: name} of the local file; `apps`: {identifier: list of
    applications} of its table [applications]; `rates`: {identifier: points per series and hour} of its table
    [points_per_series_hour]. Returns 1 if a request failed or a prefix was set aside, 0 otherwise."""
    apps = apps or {}
    rates = rates or {}
    out = export_dir() / f"export_{hours}h_{end_s}"
    changed = rate_changes(out, orgs, names, apps, rates, complement, root)
    if changed:
        # a new plan would reuse identifiers that the journal marks done: points would be missing without a word
        print(f"FAILED: {'; '.join(changed)}. Extract with another END, or set the rate back; do not delete the "
              "plan, the journal marks its requests done. Nothing extracted", flush=True)
        return 1
    s3 = cellar_client(cellar_env(addon))
    ensure_bucket(s3, bucket)
    end_us = end_s * 1_000_000
    start_us = end_us - hours * HOUR_US
    cellar_prefix = raw_prefix(hours, end_s)
    out.mkdir(parents=True, exist_ok=True)
    journal = out / "journal.csv"

    def store(path, key):
        s3.upload_file(str(path), bucket, f"{cellar_prefix}{key}")

    incomplete = []
    for org in orgs:
        name = names[org]
        listed = tuple(apps.get(org) or ())
        rate = rates.get(org, POINTS_PER_SERIES_HOUR)
        scope = inventory.scope_key(org, list(listed))
        token = inventory.read_token(org)
        run = inventory.with_network_retry(exec_with_timeout)
        run_find = inventory.with_network_retry(read_series_list)
        plan_path = plan_file(out, scope, complement, root)
        missed_path = plan_path.with_name(plan_path.stem + "_missed.json")
        if plan_path.exists():
            requests = load_plan(plan_path)
            missed = json.loads(missed_path.read_text()) if missed_path.exists() else []
            print(f"{name}: plan resumed, {len(requests)} requests", flush=True)
        else:
            t = time.time()
            pairs, missed = active_pairs(token, run_find, start_us, root=root, apps=list(listed))
            if complement:
                existing = load_plan(out / f"plan_{scope}.json")
                for earlier in sorted(out.glob(f"plan_complement*_{scope}.json")):
                    if earlier != plan_path:
                        existing += load_plan(earlier)
                requests = complement_plan(scope, pairs, existing, start_us, end_us, apps=listed, per_series_hour=rate)
                if root:  # identifiers apart from those of the first complement
                    requests = [replace(r, ident=f"{root}{r.ident}") for r in requests]
            else:
                requests = plan(scope, pairs, start_us, end_us, apps=listed, per_series_hour=rate)
            save_plan(requests, plan_path)
            # the plan only keeps what is extracted: what was set aside is kept apart, for the resumption
            missed_path.write_text(json.dumps(missed))
            print(f"{name}: {len(pairs)} active series, {len(requests)} requests "
                  f"(list in {time.time() - t:.0f} s)", flush=True)
            for missed_prefix, msg in missed:
                print(f"{name}: prefix '{missed_prefix}' set aside: {msg}", flush=True)
        ok, failed = run_requests(token, requests, run, store, journal, out)
        print(f"{name}: {ok} requests ok, {failed} failed, in s3://{bucket}/{cellar_prefix}{scope}/", flush=True)
        if failed or missed:
            incomplete.append(f"{name} ({failed} failed requests, {len(missed)} prefixes set aside)")
    s3.upload_file(str(journal), bucket, f"{cellar_prefix}journal.csv")
    if incomplete:
        # the journal says what; the exit code says that points are missing in the Cellar
        print(f"FAILED: incomplete extraction: {', '.join(incomplete)}. Run again: only the failed requests run again",
              flush=True)
        return 1
    return 0


def plan_file(out: Path, scope: str, complement: bool, root: str) -> Path:
    if complement:
        return out / f"plan_complement{'_' + root if root else ''}_{scope}.json"
    return out / f"plan_{scope}.json"


def rate_changes(out, orgs, names, apps, rates, complement, root) -> list:
    """The organisations whose existing plan was made with another rate than the file gives, one sentence each."""
    changed = []
    for org in orgs:
        path = plan_file(out, inventory.scope_key(org, list(apps.get(org) or ())), complement, root)
        if not path.exists():
            continue
        rate = rates.get(org, POINTS_PER_SERIES_HOUR)
        other = {r.per_series_hour for r in load_plan(path)} - {rate}
        if other:
            given = f"organisations.toml gives {rate}" if org in rates else f"the default is {rate}"
            changed.append(f"{names[org]}: the plan {path} was made with {sorted(other)[0]} points per series and "
                           f"hour, {given}")
    return changed


def exec_with_timeout(script: str, limit: int = MAX_FETCH_BYTES) -> str:
    """The answer of Warp 10, read up to `limit` bytes (MAX_FETCH_BYTES by default, for a FETCH): a longer one raises
    LimitReached. A FETCH request is then halved, a FIND of the series split by prefix."""
    import urllib.request
    req = urllib.request.Request(inventory.warp10_exec(), data=script.encode(), method="POST")
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:  # nosec B310  # the https Warp 10 endpoint
        body = resp.read(limit + 1)
    if len(body) > limit:
        raise inventory.LimitReached(f"answer beyond {limit} bytes")
    return body.decode()


def read_series_list(script: str) -> str:
    """The answer of a FIND of the series, read up to MAX_FIND_BYTES."""
    return exec_with_timeout(script, MAX_FIND_BYTES)


USAGE = "Usage: export.py [--complement [--prefix P]] CELLAR_ADDON BUCKET HOURS END_EPOCH_S [ORG...]"
# a prefix of classes: it goes into the regular expression of the classes, the name of the plan and the identifiers
PREFIX = re.compile(r"[A-Za-z0-9._-]+")


def parse_args(args: list) -> tuple:
    """(complement, root, CELLAR_ADDON, BUCKET, HOURS, END_EPOCH_S, ORG list); exits on the usage otherwise.
    --prefix alone would save the main plan of the scope limited to its classes, which later runs would resume. A
    prefix other than letters, digits, '-', '_' and '.' exits with a message."""
    complement = args[:1] == ["--complement"]
    args = args[complement:]
    root = ""
    if args[:1] == ["--prefix"]:
        if not complement or len(args) < 2:
            sys.exit(USAGE)
        root, args = args[1], args[2:]
        if not PREFIX.fullmatch(root):
            sys.exit(f"Error: --prefix takes letters, digits, '-', '_' and '.' only, got {root!r}")
    if len(args) < 4 or not all(re.fullmatch(r"[0-9]+", a) for a in args[2:4]):
        # without its arguments, or with badly written numbers, the script would exit on a traceback
        sys.exit(USAGE)
    addon, bucket, hours, end_s, *orgs = args
    return complement, root, addon, bucket, int(hours), int(end_s), orgs


if __name__ == "__main__":
    complement, root, addon, bucket, hours, end_s, orgs = parse_args(sys.argv[1:])
    names, _, apps, rates = inventory.load_config_or_exit()
    sys.exit(main(addon, bucket, hours, end_s, list(inventory.chosen(names, orgs)), names, complement, root, apps,
                  rates))
