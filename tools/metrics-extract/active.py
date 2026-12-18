"""Number of active series by organisation (Warp 10, activity tracking).

A single FIND SIZE operation per request: no value is read.
Beyond a million series, the count goes by first letter of class.
An organisation that fails, or a prefix not counted, is noted in the file without stopping the others: the script
then ends in failure (code 1). An organisation with an entry in [applications] counts those applications only.

Usage: active.py CSV_FILE
"""

import csv
import sys
import time
from pathlib import Path

import inventory
from inventory import any_of, child_selectors, error_message, is_limit_error, mask_token


def active_script(token: str, selector: str, since: str, apps: list = None) -> str:
    labels = f" 'app_id' '{any_of(apps)}' " if apps else ""
    return (f"{{ 'token' '{token}' 'class' '{selector}' 'labels' {{{labels}}} "
            f"'active.after' NOW {since} - }} FIND SIZE\n")


def count_active(token: str, run, since: str = "1 d", log=print, apps: list = None) -> tuple:
    """Returns (active series counted, prefixes not counted)."""
    calls = 0

    def size(selector):
        nonlocal calls
        if calls:
            time.sleep(inventory.PAUSE_SECONDS)
        calls += 1
        return inventory.parse_exec_response(run(active_script(token, selector, since, apps)))

    try:
        return size("~.*"), []
    except Exception as e:
        if not is_limit_error(e):
            raise
    total, missed = 0, []
    for prefix, selector in child_selectors(""):
        try:
            total += size(selector)
        except Exception as e:
            if not is_limit_error(e):
                raise
            log(f"  prefix '{prefix}': more than 1 million active series")
            missed.append(prefix if prefix is not None else "others")
    log(f"  {calls} requests")
    return total, missed


def main(out: Path, orgs: dict, since: str = "1 d", apps: dict = None) -> int:
    """Writes the count of each organisation. Returns 1 if an organisation failed or is counted in part. The folder
    of the file is made first: a missing one would fail the run after all its requests."""
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for org, name in orgs.items():
        token = inventory.read_token(org)
        try:
            n, missed = count_active(token, inventory.with_network_retry(inventory.exec_warpscript), since,
                                     apps=(apps or {}).get(org))
            rows.append([org, name, n, " ".join(missed), ""])
            print(f"{name}: {n} active series", flush=True)
        except Exception as e:
            rows.append([org, name, "", "", mask_token(error_message(e), token)[:200]])
            print(f"{name}: ERROR", flush=True)
        time.sleep(inventory.PAUSE_SECONDS)
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["organisation", "name", f"active_series_{since.replace(' ', '')}",
                    "prefixes_over_1_million", "error"])
        w.writerows(rows)
    incomplete = [row[1] for row in rows if row[3] or row[4]]
    if incomplete:
        # the file says what; the exit code says that the count is not whole
        print(f"FAILED: count in error or incomplete for {', '.join(incomplete)} (see {out})", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: active.py CSV_FILE")
    orgs, _, apps, _ = inventory.load_config_or_exit()
    sys.exit(main(Path(sys.argv[1]), orgs, apps=apps))
