"""Inventory of the Clever Cloud metrics series (Warp 10) by organisation.

Uses FIND only: no measured value is read.
One request per organisation, one after the other, with a pause.
The read token stays in memory and is never written.
An organisation or a prefix that fails is noted without stopping the inventory, which then ends in failure (code 1).
A prefix set aside by the configuration (table [ignore]) is wanted: it does not count as a failure.

Usage: inventory.py OUT_DIR [ORG...]

The organisations come from the local file organisations.toml, beside this script, never versioned. Template:
organisations.example.toml. An organisation is read whole, or only the applications that its entry of the table
[applications] lists. The table [points_per_series_hour] gives, by organisation, the points a series holds per hour
on average over the window, which export.py plans its requests with.
The Warp 10 endpoint is WARP10_URL, the https address of its API (/api/v0), the public endpoint of Clever Cloud by
default; the scripts add /exec to it.
"""

import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

TOKEN_URL = "https://api.clever-cloud.com/v4/stats/organisations/{org}/tokens/read"
TOKEN_REQUEST = '{"ttl":"P1D"}'
DEFAULT_WARP10_URL = "https://c2-warp10-clevercloud-customers.services.clever-cloud.com/api/v0"
PAUSE_SECONDS = 3

CONFIG_PATH = Path(__file__).resolve().parent / "organisations.toml"
EXAMPLE_PATH = CONFIG_PATH.with_name("organisations.example.toml")
ORG_ID = re.compile(r"(orga|user)_[0-9a-f-]+")
APP_ID = re.compile(r"app_[0-9a-f-]+")


class ConfigError(Exception):
    pass


def warp10_exec(env=os.environ) -> str:
    """The exec endpoint of Warp 10, built from WARP10_URL (https, the address of the API), the public one by default."""
    raw = str(env.get("WARP10_URL", "") or "").strip() or DEFAULT_WARP10_URL
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]+)*/?", raw):
        raise ConfigError(f"WARP10_URL must be an https address without query or account, such as {DEFAULT_WARP10_URL}, got {raw!r}")
    return raw.rstrip("/") + "/exec"


def load_config(path: Path = CONFIG_PATH) -> tuple:
    """Organisations to read, prefixes to ignore, applications to keep and points per series and hour, read in the
    local file.

    Returns ({id: name}, {id: {prefix: reason}}, {id: [application, ...]}, {id: points per series and hour}): an
    organisation without an entry in the third is read whole, one without an entry in the fourth is planned with the
    default of export.py.
    """
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"file of the organisations missing: {path}\n"
            f"Create it from the template: cp {EXAMPLE_PATH} {path}\n"
            "then put your organisations in it, in the form:\n"
            "  [organisations]\n"
            '  "orga_<id>" = "Name of the organisation"')
    try:
        data = tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"file of the organisations badly formed: {path}: {e}") from None
    orgs = data.get("organisations")
    if not isinstance(orgs, dict) or not orgs:
        raise ConfigError(f"{path}: table [organisations] missing or empty (template: {EXAMPLE_PATH})")
    for org, name in orgs.items():
        if not ORG_ID.fullmatch(org) or not isinstance(name, str):
            raise ConfigError(f"{path}: invalid entry in [organisations]: '{org}' "
                              "(expected: \"orga_...\" or \"user_...\" = \"name\")")
    skip = data.get("ignore", {})
    if not isinstance(skip, dict) or not all(
            isinstance(v, dict) and all(isinstance(r, str) for r in v.values()) for v in skip.values()):
        raise ConfigError(f"{path}: invalid table [ignore] "
                          "(expected: [ignore.\"orga_...\"] then prefix = \"reason\")")
    apps = data.get("applications", {})
    if not isinstance(apps, dict) or not all(
            org in orgs and isinstance(v, list) and v and all(isinstance(a, str) and APP_ID.fullmatch(a) for a in v)
            for org, v in apps.items()):
        raise ConfigError(f"{path}: invalid table [applications] (expected: \"orga_...\" = [\"app_...\", ...], "
                          "for an organisation of [organisations], with at least one application)")
    rates = data.get("points_per_series_hour", {})
    if not isinstance(rates, dict):
        raise ConfigError(f"{path}: invalid table [points_per_series_hour] (expected: [points_per_series_hour] then "
                          "\"orga_...\" or \"user_...\" = a number)")
    for org, v in rates.items():
        # at most one point a second: beyond, the rate is a mistake
        if not (org in orgs and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 3600):
            raise ConfigError(f"{path}: invalid entry in [points_per_series_hour]: '{org}' (expected: \"orga_...\" or "
                              "\"user_...\" = a number above 0 and at most 3600, for an organisation of "
                              "[organisations])")
    return orgs, skip, {org: sorted(set(v)) for org, v in apps.items()}, {org: float(v) for org, v in rates.items()}


def scope_key(org: str, apps: list = None) -> str:
    """The name of what is read: the organisation, followed by a digest of its applications when a list is given.
    It keys the local plans and the folders of the Cellar: two lists of the same organisation never mix."""
    if not apps:
        return org
    return f"{org}-{hashlib.sha256(','.join(sorted(apps)).encode()).hexdigest()[:12]}"


# AUTHENTICATE and MAXOPS are disabled on the customer Warp 10 of Clever Cloud:
# the limits (5 million operations, 1 million series per FIND) are fixed.
# Characters that can follow a class name prefix, for the split.
SPLIT_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"


def class_selector(prefix: str) -> str:
    """Selector of the classes that start with `prefix` (literal, no regex)."""
    return f"~\\Q{prefix}\\E.*" if prefix else "~.*"


def remainder_selector(prefix: str) -> str:
    """Classes that start with `prefix` followed by a character outside SPLIT_CHARS."""
    chars = SPLIT_CHARS.replace("-", "") + "\\-"
    return f"~\\Q{prefix}\\E[^{chars}].*"


def child_selectors(prefix: str) -> list:
    """Exhaustive and disjoint split of the classes longer than `prefix`.

    The class exactly equal to `prefix` is covered by `exact_selector`.
    """
    return [(prefix + c, class_selector(prefix + c)) for c in SPLIT_CHARS] + [
        (None, remainder_selector(prefix))
    ]


def exact_selector(prefix: str) -> str:
    """Class exactly equal to `prefix`."""
    return f"~\\Q{prefix}\\E"


def labels_map(labels: dict) -> str:
    return "{" + "".join(f" '{k}' '{v}'" for k, v in labels.items()) + " }"


def find_script(token: str, selector: str = "~.*", labels: dict = None) -> str:
    """WarpScript: [class, app_id] of each series, without reading values."""
    return (
        f"[ '{token}' '{selector}' {labels_map(labels or {})} ] FIND\n"
        "<% DROP DUP NAME SWAP LABELS 'app_id' GET 2 ->LIST %> LMAP\n"
    )


def sets_script(token: str, selector: str, labels: dict = None) -> str:
    """WarpScript: [classes, app_id values] in a single operation (FINDSETS)."""
    return (
        f"[ '{token}' '{selector}' {labels_map(labels or {})} ] FINDSETS\n"
        "DROP 'labels' STORE 'classes' STORE [ $classes $labels 'app_id' GET ]\n"
    )


def size_script(token: str, selector: str, labels: dict = None) -> str:
    """WarpScript: number of series, without walking through them."""
    return f"[ '{token}' '{selector}' {labels_map(labels or {})} ] FIND SIZE\n"


def any_of(values) -> str:
    """Selector that matches exactly one of the (literal) values."""
    return "~(" + "|".join(f"\\Q{v}\\E" for v in values) + ")"


def error_message(err: Exception) -> str:
    """The Warp 10 error message if there is one, else the description of the exception."""
    headers = getattr(err, "headers", None)
    msg = headers.get("x-warp10-error-message", "") if headers else ""
    return msg or f"{type(err).__name__}: {err}"


def mask_token(text: str, token: str) -> str:
    """Masks the token, whole or truncated (Warp 10 copies an extract of the script).

    Also masks any fragment of the token of at least 8 characters, dots included.
    """
    text = text.replace(token, "<MASKED>")
    text = re.sub(r"[A-Za-z0-9._-]{8,}",
                  lambda m: "<MASKED>" if m.group(0) in token else m.group(0), text)
    return re.sub(r"[A-Za-z0-9]{20,}", "<MASKED>", text)


def is_limit_error(err: Exception) -> bool:
    """Two Warp 10 limits: 5 million operations, 1 million series per FIND."""
    if isinstance(err, LimitReached):
        return True
    msg = error_message(err)
    return "exceeded maximum" in msg or "exceeded limit" in msg


NETWORK_RETRIES = 3
NETWORK_RETRY_WAIT = 30


def with_network_retry(run, wait=None):
    """Retries after a network cut; HTTP errors and timeouts go up as they are."""
    def wrapped(script):
        for attempt in range(NETWORK_RETRIES + 1):
            try:
                return run(script)
            except (urllib.error.HTTPError, TimeoutError):
                raise  # timeout: the request is too heavy, it is not sent again
            except (urllib.error.URLError, ConnectionError) as e:
                if attempt == NETWORK_RETRIES or isinstance(getattr(e, "reason", None), TimeoutError):
                    raise
                time.sleep(NETWORK_RETRY_WAIT if wait is None else wait)
    return wrapped


def summarise(pairs: list) -> dict:
    """Counts the series by class and the distinct applications."""
    classes = Counter(cls for cls, _ in pairs)
    apps = {app for _, app in pairs if app}
    return {"series": len(pairs), "apps": len(apps), "classes": classes}


def parse_exec_response(body: str) -> list:
    """Warp 10 returns the stack in JSON; the list of pairs is on top."""
    stack = json.loads(body)
    return stack[0] if stack else []


def parse_token(body: str) -> str:
    """The `token` field of the answer of the read token endpoint. The answer is never shown: it holds the token."""
    try:
        token = json.loads(body).get("token")
    except (ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or not token:
        raise ConfigError("the API gave no read token (field `token`): check that `clever login` is done and that "
                          "the organisation is one of yours")
    return token


def read_token(org: str, run=subprocess.run) -> str:
    """A Warp 10 read token of the organisation, valid one day, asked through Clever Tools (`clever curl`, logged
    in). The endpoint /v2/metrics/read answers 404."""
    out = run(["clever", "curl", "-s", "-X", "POST", "-H", "Content-Type: application/json", "-d", TOKEN_REQUEST,
               TOKEN_URL.format(org=org)], capture_output=True, text=True, check=True, timeout=120)
    return parse_token(out.stdout)


def exec_warpscript(script: str) -> str:
    req = urllib.request.Request(warp10_exec(), data=script.encode(), method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:  # nosec B310  # the https Warp 10 endpoint
        return resp.read().decode()


MAX_CALLS = 300


class TooManyCalls(Exception):
    pass


class LimitReached(Exception):
    pass


def find_pairs(token: str, run=exec_warpscript, log=print, split_root: bool = False,
               skip: dict = None, skipped: list = None, apps: list = None) -> list:
    """FIND, split when a Warp 10 limit is reached.

    1. FINDSETS gives the list of classes: it is halved until it passes.
    2. A single class that is too large is split by app_id values.
    3. A single application that is too large is counted with SIZE.
    If FINDSETS itself goes beyond the limit, the split goes by class prefix.
    `split_root` splits by first letter from the start, without a global list, for the organisations known to be too
    large. `skip`: prefixes not to query. `skipped` receives the prefixes not inventoried (ignored or failed) and
    their reason: the rest is kept. `apps`: only the series of these applications, all of them when empty.
    """
    skip = skip or {}
    skipped = [] if skipped is None else skipped
    scoped = {"app_id": any_of(apps)} if apps else {}
    calls = 0
    run = with_network_retry(run)

    def call(script, selector):
        nonlocal calls
        if calls >= MAX_CALLS:
            raise TooManyCalls(f"more than {MAX_CALLS} requests")
        if calls:
            time.sleep(PAUSE_SECONDS)
        calls += 1
        try:
            return parse_exec_response(run(script))
        except Exception as e:
            log(f"  failed on '{selector[:80]}': {mask_token(error_message(e), token)[:300]}")
            raise

    def query(selector, labels=None):
        return call(find_script(token, selector, labels or scoped), selector)

    def sets(selector, labels=None):
        classes, found = call(sets_script(token, selector, labels or scoped), selector)
        return sorted(classes or []), sorted(found or [])

    def size(selector, labels=None):
        return call(size_script(token, selector, labels or scoped), selector)

    def by_app(cls, values, total):
        """A class that is too large, split by app_id values."""
        pairs = []

        def bisect(part):
            nonlocal pairs
            try:
                pairs += query(exact_selector(cls), {"app_id": any_of(part)})
                return
            except Exception as e:
                if not is_limit_error(e):
                    raise
            if len(part) == 1:
                n = size(exact_selector(cls), {"app_id": any_of(part)})
                log(f"  {cls} / {part[0]}: {n} series counted without detail")
                pairs += [[cls, part[0]]] * n
                return
            bisect(part[:len(part) // 2])
            bisect(part[len(part) // 2:])

        log(f"  split of the class '{cls}' by app_id ({len(values)} values)")
        if values:
            bisect(values)
        missing = total - len(pairs)
        if missing < 0:  # series created between the count and the walk
            log(f"  {cls}: {-missing} series appeared during the inventory")
        elif missing:
            log(f"  {cls}: {missing} series without app_id")
            pairs += [[cls, None]] * missing
        return pairs

    def by_classes(classes):
        """Halves the list of classes until it passes under the limits."""
        if len(classes) == 1:
            cls = classes[0]
            total = size(exact_selector(cls))
            _, values = sets(exact_selector(cls))
            return by_app(cls, values, total)
        pairs = []
        for half in (classes[:len(classes) // 2], classes[len(classes) // 2:]):
            try:
                pairs += query(any_of(half))
            except Exception as e:
                if not is_limit_error(e):
                    raise
                pairs += by_classes(half)
        return pairs

    def explore(prefix, selector, force_split=False):
        if not force_split:
            try:
                return query(selector)
            except Exception as e:
                if not is_limit_error(e) or prefix is None:
                    raise
        try:
            if force_split:  # no global list: too heavy for the large organisations
                raise LimitReached()
            classes, _ = sets(selector)
        except Exception as e:
            if not is_limit_error(e):
                raise
            log(f"  split of the prefix '{prefix}'")
            pairs = query(exact_selector(prefix)) if prefix else []
            for child_prefix, child_selector in child_selectors(prefix):
                if child_prefix in skip:
                    log(f"  prefix '{child_prefix}' ignored: {skip[child_prefix]}")
                    skipped.append((child_prefix, skip[child_prefix]))
                    continue
                try:
                    pairs += explore(child_prefix, child_selector)
                except TooManyCalls:
                    raise
                except Exception as e:  # a failed prefix does not erase the others
                    reason = mask_token(error_message(e), token)[:200]
                    skipped.append((child_prefix if child_prefix is not None else "others", reason))
            return pairs
        log(f"  split of '{prefix}' in {len(classes)} classes")
        return by_classes(classes) if classes else []

    try:
        pairs = explore("", class_selector(""), force_split=split_root)
    finally:
        log(f"  {calls} requests")
    return pairs


def main(out_dir: Path, orgs: dict, skip: dict = None, suffix: str = "",
         split_root: bool = False, apps: dict = None) -> int:
    """Writes the inventory. Returns 1 if an organisation or a prefix not set aside by the configuration failed."""
    out_dir.mkdir(parents=True, exist_ok=True)
    totals = []
    failed = []
    by_class = []
    for org, name in orgs.items():
        try:
            token = read_token(org)
            skipped = []
            pairs = find_pairs(token, split_root=split_root, skip=(skip or {}).get(org), skipped=skipped,
                               apps=(apps or {}).get(org))
            s = summarise(pairs)
            note = " | ".join(f"not inventoried '{p}': {r}" for p, r in skipped)
            wanted = (skip or {}).get(org) or {}
            failed += [f"{name} prefix {p}" for p, _ in skipped if p not in wanted]
            totals.append([org, name, s["series"], s["apps"], len(s["classes"]), note])
            by_class += [[org, name, c, n] for c, n in sorted(s["classes"].items())]
            print(f"{name}: {s['series']} series, {s['apps']} applications", flush=True)
        except Exception as e:  # an organisation that fails does not stop the inventory
            totals.append([org, name, "", "", "", type(e).__name__ + ": " + str(e)[:200]])
            failed.append(name)
            print(f"{name}: ERROR {type(e).__name__}", flush=True)
        time.sleep(PAUSE_SECONDS)

    with open(out_dir / f"inventory_organisations{suffix}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["organisation", "name", "series", "applications", "classes", "error"])
        w.writerows(totals)
    with open(out_dir / f"inventory_classes{suffix}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["organisation", "name", "class", "series"])
        w.writerows(by_class)
    if failed:
        # the files say what; the exit code says that the inventory is not whole
        print(f"FAILED: incomplete inventory: {', '.join(failed[:10])}", flush=True)
        return 1
    return 0


def chosen(names: dict, wanted: list) -> dict:
    """The organisations named on the command line, all of the file when none is named. An organisation absent from
    the file stops the script: its name, its list of applications and its ignored prefixes would be unknown."""
    unknown = [o for o in wanted if o not in names]
    if unknown:
        sys.exit(f"Error: {unknown[0]} is not in organisations.toml")
    return {o: n for o, n in names.items() if not wanted or o in wanted}


def load_config_or_exit() -> tuple:
    """load_config for the scripts: a clear message and an exit if the file or WARP10_URL is wrong."""
    try:
        warp10_exec()
        return load_config()
    except ConfigError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: inventory.py OUT_DIR [ORG...]")
    orgs, skip, apps, _ = load_config_or_exit()
    selected = chosen(orgs, sys.argv[2:])
    big = bool(sys.argv[2:])
    sys.exit(main(Path(sys.argv[1]), selected, skip, "_large" if big else "", split_root=big, apps=apps))
