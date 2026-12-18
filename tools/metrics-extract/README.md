# metrics-extract: Warp 10 metrics of Clever Cloud organisations

For an operator who wants real series in the [metrics example](../../examples/metrics/README.md). This tool is not part of the product: it has no version of its own, and its changes have no line in the change log unless they ask users of the product to act. It reads the Warp 10 metrics of your Clever Cloud organisations and writes them, raw, to a Cellar bucket, where the loader of the example prepares and loads them.

It runs on a workstation logged in with Clever Tools: it reads the Warp 10 read token of each organisation and the keys of the Cellar add-on through `clever`, keeps them in memory and never prints them.

## Organisations

List them in `organisations.toml` beside the scripts (copy `organisations.example.toml`; git ignores the copy). The template explains each table:

- `[organisations]`: the organisations to read, with a name for the logs.
- `[ignore]`: class prefixes that `inventory.py` leaves out.
- `[applications]`: read only these applications of an organisation.
- `[points_per_series_hour]`: the points a series holds per hour on average, by organisation, 60 without an entry, a number above 0 and at most 3600. An organisation of short-lived applications (jobs, trials, continuous integration tasks) holds far fewer: give its rate, or the plan holds thousands of nearly empty requests. A plan is resumed only with the rate it was made with: another rate in the file stops the extraction before any request. Extract with another `END` to use it.

Measure the rate of an organisation with `rate.py`, on one class, with the `HOURS` and `END` of the extraction. From the root of the repository:

```bash
cd tools/metrics-extract
END=$(( $(date +%s) / 3600 * 3600 ))
uv run python3 rate.py 24 "$END" orga_00000000-0000-0000-0000-000000000001 cpu.usage_idle
# Example organisation: 50 series of cpu.usage_idle, 36000 points in 24 h: 30 points per series and hour
```

Warp 10 counts the series and their points; only the two numbers come back, and the read token stays in memory. An organisation with an entry in `[applications]` is measured on those applications. Write a rate two or three times higher than the one measured, at most 3600: a request that holds more than planned is halved, and many halvings cost time.

## Extract

In the same terminal, in `tools/metrics-extract` and with the same `END`:

```bash
uv run --with boto3==1.44.9 python3 export.py cellar_00000000-0000-0000-0000-000000000000 metrics-export 24 "$END"
```

It writes `raw-metrics/24h-<END>/<scope>/` in the bucket: gzip files of Warp 10 JSON, one series per line. Run it again after a failure: only failed requests run again.

The plans and the journal stay in `EXPORT_DIR`, `work/metrics-export` of the repository by default (git ignores `work/`). Each answer goes through a local file that its owner alone can read, removed once sent or failed.

A request is planned at 500,000 points, an answer of about 15 MB. An answer of points beyond 64 MiB is cut there and its request halved, then run again, like one that Warp 10 refuses for its limits. A rate set too low makes every request of the plan run this way: each extra halving reads up to 64 MiB more for each piece. When the journal shows many `split` lines for an organisation, measure its rate again, write it in `[points_per_series_hour]` and extract with another `END`. The list of the series, read before the plan, has a cap of its own, 256 MiB: beyond, it is split by class prefix.

Then [prepare and load](../../examples/metrics/README.md#extract-prepare-load) with the loader of the example.

| Script | What it does |
|---|---|
| `inventory.py OUT_DIR [ORG...]` | Counts series by class. |
| `active.py CSV_FILE` | Counts series active in the last day. |
| `rate.py HOURS END_EPOCH_S ORG CLASS` | Measures the points per series and hour of an organisation on one class (letters, digits, `-`, `_` and `.`). |
| `export.py [--complement [--prefix P]] CELLAR_ADDON BUCKET HOURS END_EPOCH_S [ORG...]` | Exports `HOURS` hours of points to the bucket. `--complement` fetches what a first run missed; `--prefix P` limits it to the classes that start with `P` (letters, digits, `-`, `_` and `.`). |

Write `OUT_DIR` and `CSV_FILE` under `work/` at the root of the repository (`../../work/` from here) or outside the repository: a file left in the checkout stops every `tofu plan` of the examples, which want a clean checkout.

The Warp 10 endpoint is `WARP10_URL`, the public endpoint of Clever Cloud by default. Several organisations can be extracted at the same time, one `export.py` per organisation, each with its `ORG` argument and the same `HOURS` and `END`: they share the folder and the journal. Never run two on the same organisation: they would write the same plan. A run without `ORG` covers every organisation of `organisations.toml`. The Warp 10 cluster is shared with every customer: a few at a time at most.

## Tests

From the root of the repository:

```bash
cd tools/metrics-extract
uv run --with pytest==9.2.0 --with pytest-xdist==3.8.0 --with pytest-timeout==2.4.0 pytest -n 4 -x --timeout=30
```

They make no call to Warp 10, Clever Cloud or Cellar. `scripts/verify.sh full --step metrics-extract --accept-partial` runs them as the continuous integration does.
