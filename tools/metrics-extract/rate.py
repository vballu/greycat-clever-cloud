"""Points per series and hour of one organisation, the rate of its entry of [points_per_series_hour].

One FETCH of one class over the window of an extraction with the same HOURS and END_EPOCH_S, with the margin of one
day of export.py: Warp 10 counts the series and their points, and answers these two numbers only. An organisation with
an entry in [applications] is measured on those applications. The read token stays in memory and is never shown.

Usage: rate.py HOURS END_EPOCH_S ORG CLASS
  CLASS: an exact class (letters, digits, '-', '_', '.'), such as cpu.usage_idle.
"""

import json
import math
import re
import sys

import export
import inventory
from inventory import error_message, mask_token

USAGE = "Usage: rate.py HOURS END_EPOCH_S ORG CLASS"


def count_script(token: str, r: export.Request) -> str:
    """The FETCH of export.py, then the series and their points: the points stay in Warp 10."""
    return export.fetch_script(token, r).rstrip("\n") + " DUP SIZE SWAP 0 SWAP <% SIZE + %> FOREACH\n"


def measure(token: str, run, org: str, cls: str, apps: tuple, hours: int, end_s: int) -> tuple:
    """(series, points) of the class over the window [END - HOURS h, END[."""
    end_us = end_s * 1_000_000
    r = export.Request(org, (cls,), tuple(apps), end_us - hours * export.HOUR_US, end_us)
    points, series = json.loads(run(count_script(token, r)))  # Warp 10 gives the stack from its top
    return series, points


def plain(x: float) -> str:
    """Three significant digits, or a whole number from 1000 up, without an exponent: the number is copied into
    organisations.toml."""
    text = f"{x:.{max(0, 2 - math.floor(math.log10(x)))}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def main(hours: int, end_s: int, org: str, cls: str, names: dict, apps: dict = None) -> int:
    """Prints the rate of the organisation; returns 1 if it cannot be measured on this class."""
    name = names[org]
    token = inventory.read_token(org)
    try:
        series, points = measure(token, inventory.with_network_retry(export.exec_with_timeout), org, cls,
                                 tuple((apps or {}).get(org) or ()), hours, end_s)
    except Exception as e:
        print(f"FAILED: {name}: {mask_token(error_message(e), token)[:200]}", flush=True)
        return 1
    if not points:
        print(f"FAILED: {name}: no point of {cls} in the window ({series} series): measure another class", flush=True)
        return 1
    print(f"{name}: {series} series of {cls}, {points} points in {hours} h: "
          f"{plain(points / series / hours)} points per series and hour", flush=True)
    return 0


def parse_args(args: list) -> tuple:
    """(HOURS, END_EPOCH_S, ORG, CLASS); exits on the usage otherwise, or with a message on a CLASS outside its
    characters, which goes into the script."""
    if len(args) != 4 or not re.fullmatch(r"[1-9][0-9]*", args[0]) or not re.fullmatch(r"[0-9]+", args[1]):
        sys.exit(USAGE)
    if not export.PREFIX.fullmatch(args[3]):
        sys.exit(f"Error: CLASS takes letters, digits, '-', '_' and '.' only, got {args[3]!r}")
    return int(args[0]), int(args[1]), args[2], args[3]


if __name__ == "__main__":
    hours, end_s, org, cls = parse_args(sys.argv[1:])
    names, _, apps, _ = inventory.load_config_or_exit()
    inventory.chosen(names, [org])
    sys.exit(main(hours, end_s, org, cls, names, apps))
