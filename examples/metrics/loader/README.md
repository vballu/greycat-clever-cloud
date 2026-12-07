# The loader application of the metrics example

For anyone who runs or changes the loader of the metrics example. `loader.tf` creates the application and sets these settings from the `loader` variable ([Extract, prepare, load](../README.md#extract-prepare-load)).

`start.sh` runs the task named by `TASK`, then waits: `prepare` (`prepare.py`: one line per series, points sorted, duplicates removed) or `load` (`loader.py`: imports into GreyCat with the `automate` account, resumes from its journals). A failed task is in the log; the application does not restart.

| Setting | Default | Role |
|---|---|---|
| `CELLAR_BUCKET`, `SOURCE_PREFIX` | required | Bucket and folder read. |
| `PREPARE_PREFIX` | required for `prepare` | Where prepared data go. |
| `TARGET_NAME`, `TARGET_URL`, `GC_AUTOMATE_PASSWORD` | required | Installation name (results in `results/<TARGET_NAME>/`), private address of GreyCat, password of `automate`. |
| `PARTS` | 256 | Objects written by `prepare`. |
| `FILES_PER_LOT` | 16 | Objects per import. Larger lots keep the store smaller. |
| `MAX_STORE_GB` | 0 | Store size that stops the load. 0: no limit. |
| `TASK_CLASS`, `READY_WAIT_SECONDS`, `WORK_DIR` | `large`, 1800, `work` | Worker class, wait for GreyCat, local folder. |

## Extraction scripts

| Script | What it does |
|---|---|
| `extract/inventory.py OUT_DIR [ORG...]` | Counts series by class. |
| `extract/active.py CSV_FILE` | Counts series active in the last day. |
| `extract/export.py [--complement] CELLAR_ADDON BUCKET HOURS END_EPOCH_S [ORG...]` | Exports `HOURS` hours of points to the bucket. `--complement` fetches what a first run missed. |

## Tests

```bash
uv run --locked --with pytest==9.2.0 --with pytest-xdist==3.8.0 --with pytest-timeout==2.4.0 pytest tests -n 4 -x --timeout=30
```
