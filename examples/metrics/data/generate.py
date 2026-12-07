"""Writes synthetic time series as ndjson, one series per line, in the form that `ingest` reads.

Each line is {"c": class, "l": labels, "v": [[time in microseconds, value], ...]}. Labels are made up: app_1, orga_1,
host_1. The same seed gives the same file.

    python3 generate.py --apps 10 --points 1440 | python3 load.py --url "$URL" --account loader -
"""

import argparse
import json
import math
import random
import sys

CLASSES = ("cpu.idle", "mem.used", "net.bytes_in")
STEP_US = 60_000_000  # one point a minute
START_US = 1_793_000_000_000_000


def series(apps, orgs, points, seed):
    """Yields one series per application and class, each application in one organisation."""
    rng = random.Random(seed)
    for a in range(1, apps + 1):
        labels = {"app_id": f"app_{a}", "owner_id": f"orga_{(a - 1) % orgs + 1}", "host": f"host_{a}"}
        for cls in CLASSES:
            base = rng.uniform(10, 90)
            values = [[START_US + i * STEP_US, round(base + 10 * math.sin(i / 60) + rng.uniform(-2, 2), 3)]
                      for i in range(points)]
            yield {"c": cls, "l": labels, "v": values}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apps", type=int, default=10)
    parser.add_argument("--orgs", type=int, default=3)
    parser.add_argument("--points", type=int, default=1440)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", default="-")
    args = parser.parse_args(argv)
    if min(args.apps, args.orgs, args.points) < 1:
        parser.error("--apps, --orgs and --points are at least 1")
    out = sys.stdout if args.out == "-" else open(args.out, "w", encoding="utf-8")
    with out:
        for line in series(args.apps, args.orgs, args.points, args.seed):
            out.write(json.dumps(line, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
