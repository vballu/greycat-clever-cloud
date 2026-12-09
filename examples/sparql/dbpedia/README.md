# French DBpedia

For anyone who has done the [EuroVoc tutorial](../eurovoc/README.md) and wants a large dataset: this tutorial loads the French DBpedia (about 343 million triples) into the graph `dbpedia`. On GreyCat 8.4.665 and a Clever Cloud 3XL instance (16 cores, 32 GB), sorting and loading take about 3 hours, plus about 3 minutes for the object sets, and the data take 35 GB of storage: plan for that much.

You need the same as for EuroVoc. `<dump>` is the date of the dump, such as 2022-03-01.

## 1. List and upload the dump

```bash
mkdir -p work
uv run python dbpedia/list_dumps.py https://prod-dbpedia.inria.fr/dumps/lastUpdate/ > work/dumps.txt
xargs uv run --locked --project "$REPO/extensions/sparql/tools" python "$REPO/extensions/sparql/sources/cellar_upload.py" \
  "$ADDON" "$BUCKET" dbpedia/fr/<dump>/turtle < work/dumps.txt
```

`list_dumps.py` is tested against a fake index only: compare `work/dumps.txt` with the folder in a browser before uploading. The upload streams each file, without writing to disk.

## 2. Convert, sort, load, verify

In `terraform.tfvars` of `examples/sparql`, run each step with `tofu apply -var target=linux` and wait for `task ... done`:

```hcl
automate = {
  flavor        = "<instance size>"
  cellar_id     = "<ID of the Cellar add-on>"
  cellar_bucket = "<bucket>"
  tasks         = ["convert_turtle"]
  settings = {
    SOURCE_PREFIX = "dbpedia/fr/<dump>/turtle/"
    DEST_PREFIX   = "dbpedia/fr/<dump>/ntriples/"
    BASE_IRI      = "http://fr.dbpedia.org/"
  }
}
```

1. `convert_turtle`, as above. A second run converts only what is missing.
2. `tasks = ["bulk_sort"]` with `SOURCE_PREFIX = "dbpedia/fr/<dump>/ntriples/"` and `SORTED_SET_PREFIX = "dbpedia/fr/<dump>/sorted"`.
3. Same, with `SORT_WORDS_ONLY = "1"`.
4. `tasks = ["bulk_load", "verify"]`, adding `TARGET_GRAPH = "dbpedia"` and `LOAD_WORDS = "1"`. The load resumes after an interruption.

The report is `results/<name>/verification_dbpedia.json`. Then set `tasks = []`.

## 3. Query and benchmark

Query as in the EuroVoc tutorial with `GRAPH <urn:graph:dbpedia>`, or use the [queries to try](../docs/queries-to-try.md).
To benchmark, follow [Reproducing](../docs/reproducing.md) with `queries_file = "dbpedia/benchmark_queries.json"` and `long = true` for the two long queries.
