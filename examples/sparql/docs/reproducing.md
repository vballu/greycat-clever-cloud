# Reproducing the measurements

For anyone who wants to benchmark their installation against the extension's reference figures (`extensions/sparql/docs/measurements.md`).

1. Load EuroVoc and DBpedia on one installation, with the two tutorials.
2. After a first apply, read the bridge's private address and pass the reader password:

   ```bash
   tofu output -raw bridge_private_url
   export TF_VAR_benchmark_password="$(tofu output -raw reader_password)"
   ```

3. Run the benchmark once per query file:

   ```hcl
   automate = {
     ...
     tasks    = ["benchmark"]
     settings = {}
   }
   benchmark = {
     bridge_url   = "<value of tofu output bridge_private_url>"
     queries_file = "eurovoc/benchmark_queries.json"   # then dbpedia/benchmark_queries.json
     run          = "eurovoc-<date>"
     long         = false                              # true for DBpedia's long queries
   }
   ```

4. Compare by query ID: the IDs match the published tables.
5. Set `tasks = []` and remove `benchmark`: `run` also names the results folder of the load tools.

Results go to `results/<name>/<run>/` in the Cellar (`measurements.csv`, `summary.md`).
Never benchmark through the public address: it goes through the shared load balancer.
Other settings of the tool go in `automate.settings`; `extensions/sparql/tools/benchmark.py` lists them.
To compare with the reference, leave `TRIPLESTORE_READ_WEIGHT_PERCENT` unset.
