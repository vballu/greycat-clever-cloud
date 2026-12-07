"""Sends an ndjson file of series to GreyCat with `metrics::ingest`, in batches.

    GREYCAT_PASSWORD=... python3 load.py --url http://localhost:8080 --account loader series.ndjson

The password is read from GREYCAT_PASSWORD, never from the command line. Stops at the first error.
"""

import argparse
import json
import os
import sys
import urllib.request

TIMEOUT_S = 60


def call(url, function, arguments, token=None):
    """Calls an exposed function and returns its decoded answer. An HTTP error raises."""
    request = urllib.request.Request(f"{url.rstrip('/')}/{function}", data=json.dumps(arguments).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
    if token:
        request.add_header("Authorization", token)
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as answer:  # nosec B310  # the operator's GreyCat address
        return json.loads(answer.read() or "null")


def batches(lines, size):
    batch = []
    for line in lines:
        if line.strip():
            batch.append(json.loads(line))
            if len(batch) == size:
                yield batch
                batch = []
    if batch:
        yield batch


def load(url, account, password, lines, size):
    """Logs in, then sends every batch. Returns the totals of series, points and skipped points."""
    token = call(url, "runtime::Identity::login", [account, password])
    total = {"series": 0, "points": 0, "skipped": 0}
    for batch in batches(lines, size):
        result = call(url, "metrics::ingest", [batch], token)
        for key in total:
            total[key] += result[key]
    return total


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True, help="address of GreyCat")
    parser.add_argument("--account", default="loader")
    parser.add_argument("--batch", type=int, default=100, help="series per call")
    parser.add_argument("file", help="ndjson file, - for standard input")
    args = parser.parse_args(argv)
    password = os.environ.get("GREYCAT_PASSWORD")
    if not password:
        parser.error("GREYCAT_PASSWORD is not set")
    if args.batch < 1:
        parser.error("--batch is at least 1")
    source = sys.stdin if args.file == "-" else open(args.file, encoding="utf-8")
    with source:
        total = load(args.url, args.account, password, source, args.batch)
    print(json.dumps(total))


if __name__ == "__main__":
    main()
