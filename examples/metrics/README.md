# metrics: time series

For anyone who wants to store and query time series in GreyCat: this example deploys a metrics program on `linux` or `cke`, loads synthetic data, and can load a real extraction of Clever Cloud metrics.

A series is a class (such as `cpu.idle`) and its labels. Functions: `metrics::ingest`, `metrics::import_file`, `metrics::window`, `metrics::app_series`, `metrics::class_mean`, `metrics::stats` (the indexes are complete when `pending` is 0).

## Prerequisites

- OpenTofu 1.10 or later, Python 3.13 or later, git, curl, jq, and kubectl for `cke`.
- Clever Tools, logged in. `jq -er '.profiles[0].token' ~/.config/clever-cloud/clever-tools.json` prints your token, `.profiles[0].secret` your secret.
- This checkout clean, at a commit that a branch or tag of `code.repository` points to.

## Deploy

```bash
cd examples/metrics
cp terraform.tfvars.example terraform.tfvars   # organisation, code (repository and commit)
export TF_VAR_clever_token=... TF_VAR_clever_secret=... TF_VAR_state_passphrase=...
tofu init
tofu apply -var target=linux                   # or -var target=cke
```

| Variable | Default | Effect |
|---|---|---|
| `cluster_topology` | an `XL` cluster | `cke`: `{type="ALL_IN_ONE",flavor="M"}` is enough for a trial. |
| `node_port` | 30880 | `cke`: the port of GreyCat on the node, reached from the cluster's Network Group at `greycat_private_url`. `null` on a cluster of several nodes: no loader then, GreyCat through `kubectl port-forward` only. |
| `greycat_settings` | `{}` | Further `GC_*` and `GREYCAT_*` settings. |
| `loader` | null | The loader application ([below](#extract-prepare-load)). |
| `backup` | off | `linux` only: restic backups ([Backups](../../deploy/linux/docs/backups.md)). |
| `backup_hours` | 0: off | A full archive every N hours, kept on the volume. Not with `backup`; set it after a load. |

Set `URL`: `$(tofu output -raw greycat_url)` on `linux` with `public_domain`; `greycat_private_url` from the Network Group otherwise. On `cke`, run `umask 077; tofu output -raw kubeconfig > kubeconfig`, then `eval "$(tofu output -raw port_forward_command)"` in another terminal, and use `URL=http://127.0.0.1:18080`.

## Load synthetic data

```bash
export GREYCAT_PASSWORD=$(tofu output -json account_passwords | jq -r .loader)
python3 data/generate.py --apps 10 --points 1440 | python3 data/load.py --url "$URL" --account loader -

call() { printf 'header = "Authorization: %s"\n' "$1" | curl -sf --max-time 30 -K - -X POST "$URL/$2" --data-binary "$3"; }
TOKEN=$(jq -Rn '["loader", input]' <<<"$GREYCAT_PASSWORD" | curl -sf --max-time 30 -X POST "$URL/runtime::Identity::login" --data-binary @- | jq -r .)
call "$TOKEN" metrics::stats '[]'
call "$TOKEN" metrics::app_series '["app_1"]'
```

Write no file in this folder: a stray file stops every later plan.

## Extract, prepare, load

A real dataset goes in three steps:

1. **Extract**: put the raw series in a folder of the bucket, as files ending in `.ndjson.gz`: one series per line, a JSON object with its class `c`, its labels `l`, its points `v`, each `[time in microseconds, ..., value]`, and optionally its attributes `a`, the Warp 10 JSON form. A series may come back on several lines and files. [tools/metrics-extract](../../tools/metrics-extract/README.md) makes them from the Warp 10 metrics of your Clever Cloud organisations, under `raw-metrics/<hours>h-<END>/<scope>/`, `END` being the end of the window in seconds and `<scope>` the organisation, followed by a digest of its applications when they are listed. It is not part of the example.
2. **Prepare**: set `loader` with `task = "prepare"`, `prefix` = the folder of step 1 (such as `raw-metrics/24h-<END>/<scope>/`) and `prepare_prefix = "series-metrics/24h-<END>/<scope>/"`, apply, and wait for `preparation done` in `clever logs --app "$(tofu output -raw loader_application)"`.
3. **Load**: set `loader` with `prefix = "series-metrics/24h-<END>/<scope>/"` (the task defaults to `load`), apply, and wait for `load done`.

```hcl
loader = {
  cellar_id     = "cellar_00000000-0000-0000-0000-000000000000"
  cellar_bucket = "metrics-export"
  prefix        = "series-metrics/24h-<END>/<scope>/"
}
```

[loader/README.md](loader/README.md) gives the loader's settings.

**If loading looks stuck:** `call "$TOKEN" metrics::stats '[]'` gives `"loading": true` after a loader stopped mid-load. Call `call "$TOKEN" metrics::end_load '[]'` with the `loader` account, and indexing starts again.
When done, set `loader = null` and apply: the store keeps the series.

**The journals in `results/<name>/` outlive the store.** A new installation with the same `name` would skip every object already recorded and load nothing. Delete `results/<name>/` from the bucket first, with any S3 client.

## Destroy

```bash
tofu apply -var target=linux -var force_destroy_data=true   # or target=cke
tofu destroy -var target=linux
```

## Tests

```bash
greycat test
python3 -m pytest data -n 4 -x --timeout=30
tofu init -backend=false && tofu test
```
