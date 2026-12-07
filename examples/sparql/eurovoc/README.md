# EuroVoc

For anyone trying the SPARQL extension for the first time: this tutorial loads EuroVoc, the European Union's thesaurus (about 4.2 million triples), into the graph `eurovoc`.

You need an installation from [examples/sparql](../README.md) with `automate` set, and a work machine with uv, Clever Tools and a clone of this repository (`$REPO`). `$ADDON` and `$BUCKET` are the Cellar add-on and bucket of the datasets.

## 1. Download

```bash
mkdir -p work/eurovoc
curl -sS --fail --max-time 300 -G https://publications.europa.eu/webapi/rdf/sparql \
  -H 'Accept: text/csv' \
  --data-urlencode 'query=SELECT ?p (COUNT(*) AS ?n) WHERE { GRAPH <http://eurovoc.europa.eu/100141> { ?s ?p ?o } } GROUP BY ?p' \
  -o work/eurovoc/predicates.csv
uv run python eurovoc/fetch_eurovoc.py work/eurovoc
```

The script checks every predicate count and ends with `expected <count>, distinct <count>`. On a shortfall it exits with 1 and prints the command that fetches the missing predicates again.

## 2. Upload

```bash
uv run --locked --project "$REPO/extensions/sparql/tools" python "$REPO/extensions/sparql/sources/cellar_upload.py" \
  "$ADDON" "$BUCKET" eurovoc/<version>/source work/eurovoc/eurovoc.nt
```

Then delete `work/eurovoc`.

## 3. Sort, load, verify

In `terraform.tfvars` of `examples/sparql`, run three steps, each followed by `tofu apply -var target=linux` and `task ... done` in the logs:

```hcl
automate = {
  flavor        = "<instance size>"
  cellar_id     = "<ID of the Cellar add-on>"
  cellar_bucket = "<bucket>"
  tasks         = ["bulk_sort"]
  settings = {
    SOURCE_KEY        = "eurovoc/<version>/source/eurovoc.nt"
    SORTED_SET_PREFIX = "eurovoc/<version>/sorted"
  }
}
```

1. `tasks = ["bulk_sort"]`, as above.
2. Same, with `SORT_WORDS_ONLY = "1"`: builds the word index.
3. `tasks = ["bulk_load", "verify"]`, adding `TARGET_GRAPH = "eurovoc"` and `LOAD_WORDS = "1"`.

The verification report is `results/<name>/verification_eurovoc.json`; `verify.py` exits with 0 when nothing is missing (other codes in `extensions/sparql/docs/operations.md`). Then set `tasks = []`.

## 4. Query and benchmark

```bash
cd examples/sparql
printf 'user = "%s:%s"\n' "$(tofu output -raw reader_username)" "$(tofu output -raw reader_password)" | curl -sS --fail --max-time 60 -K - \
  -H 'Accept: text/csv' \
  --data-urlencode 'query=SELECT ?l { GRAPH <urn:graph:eurovoc> { <http://eurovoc.europa.eu/1000> <http://www.w3.org/2004/02/skos/core#prefLabel> ?l FILTER(LANG(?l) = "en") } }' \
  "$(tofu output -raw sparql_endpoint)"
```

More in [queries to try](../docs/queries-to-try.md). To benchmark, follow [Reproducing](../docs/reproducing.md) with `queries_file = "eurovoc/benchmark_queries.json"`.
