# Operations

For anyone running the Oxigraph server: loading data, writing, logs, updates, backups and removal.

## Loading

`load` lists N-Triples files (`.nt` or `.nt.gz`) of the bucket of `cellar`, each with its named graph. The application loads them at start, before serving.

```hcl
dedicated_cellar = true
load = {
  sources = [
    { graph = "https://example.org/graph/one", source = "one/data.nt.gz" },
    { graph = "https://example.org/graph/two", source = "two/" },   # every file under the prefix
  ]
}
```

With `dedicated_cellar`, apply once without `load` to create the bucket, upload with any S3 client (`tofu output -raw cellar_bucket`, `tofu output -json cellar_access`), then add `load` and apply.
With aws-cli 2, set `AWS_REQUEST_CHECKSUM_CALCULATION=when_required` and `AWS_RESPONSE_CHECKSUM_VALIDATION=when_required`, or Cellar refuses the upload.

`data/store.loads.csv` records loaded files: none loads twice. Each file load stops after `load.step_hours`, and any error stops the start.
The gate refuses request bodies over 64 MiB: larger datasets go through the load.

## Writing

The store is read-only by default. `writable = true` serves it read-write.
Concurrent updates that read then write the same values (`DELETE ... INSERT ... WHERE`) lose updates with no error: send them one at a time.

## Opening the query page

`query_page = true` relays Oxigraph's query page on `/`, behind the password. It is refused with `public_access`: browsers resend saved credentials on cross-site requests.
Open it through a login proxy in the Network Group that adds the gate's account, denies framing, refuses cross-site requests, and allows only `/` without a query string. Never open the page from a link: it runs the query in its address.

## Everyday tasks

| Task | How |
|---|---|
| Logs | `clever logs --app "$(tofu output -raw oxigraph_application)"` |
| New commit | Set its hash in `code.commit`, then `tofu plan` and `tofu apply`. |
| Drift | `tofu plan -detailed-exitcode`: exit code 2 means drift. |
| Update Oxigraph | Set `oxigraph_release` (a 0.5.x version and its SHA-256), then apply. Take a backup first: a store written by a later release may not open with an earlier one. |

Settings set by hand on the application disappear at the next `apply`.
In the log, `ERROR: ...` means the start stopped, and `backup: FAILED` or `backup: ALERT` a backup problem.

## Backups

Off by default. With `backup`, the application copies its store every `interval_hours` and restic sends it, encrypted, to the bucket of `cellar` (under `restic/<name>`) or to `backup.repository`.

```hcl
backup = {
  interval_hours       = 24
  keep_daily           = 7
  keep_weekly          = 4
  keep_monthly         = 6
  check_interval_hours = 168
  max_age_hours        = 30 # alert after 30 hours without a snapshot
}
```

Keep `tofu output -raw restic_password` outside the platform: without it, backups cannot be read.
A run checks 5 % of the data every `check_interval_hours`, and logs `backup: ALERT backup too old` when the latest snapshot is older than `max_age_hours`.

### Restore on your workstation

```bash
export RESTIC_REPOSITORY="$(tofu output -raw restic_repository)"   # with backup.repository
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...             # keys of that bucket
export RESTIC_PASSWORD="$(tofu output -raw restic_password)"
restored="$(mktemp -d)"
restic restore latest --target "$restored"
oxigraph serve-read-only --location "$restored"
```

In the bucket of `cellar`, the repository is `s3:https://<host>/<bucket>/restic/<name>`; with `dedicated_cellar`, `tofu output -json cellar_access` gives the host and keys.

### Put a snapshot back on the application

Restore next to the store, stop Oxigraph, and swap:

```bash
app="$(tofu output -raw oxigraph_application)"
clever ssh --app "$app" --command 'set -eu; cd "$APP_HOME/examples/sparql/compare-oxigraph"; store="$PWD/data/store"
test ! -e "$store.restored"
if [ "$OXIGRAPH_BACKUP_DESTINATION" = cellar ]; then
  export RESTIC_REPOSITORY="s3:https://$CELLAR_ADDON_HOST/$OXIGRAPH_BACKUP_BUCKET/$OXIGRAPH_BACKUP_PREFIX"
  export AWS_ACCESS_KEY_ID="$CELLAR_ADDON_KEY_ID" AWS_SECRET_ACCESS_KEY="$CELLAR_ADDON_KEY_SECRET"
else
  export AWS_ACCESS_KEY_ID="$OXIGRAPH_BACKUP_S3_KEY_ID" AWS_SECRET_ACCESS_KEY="$OXIGRAPH_BACKUP_S3_KEY_SECRET"
  if [ -n "${OXIGRAPH_BACKUP_S3_REGION:-}" ]; then export AWS_DEFAULT_REGION="$OXIGRAPH_BACKUP_S3_REGION"; fi
fi
~/.oxigraph/bin/restic restore latest --host "$OXIGRAPH_BACKUP_HOST" --target "$store.restored"
test -e "$store.restored/CURRENT"'

clever ssh --app "$app" --command 'set -eu; cd "$APP_HOME/examples/sparql/compare-oxigraph"; store="$PWD/data/store"
test -e "$store.restored/CURRENT"; test ! -e "$store.before-restore"
if pgrep -f "bin/[o]xigraph-[^ ]* backup" >/dev/null; then echo "a backup run is copying the store: try again later" >&2; exit 1; fi
pkill -TERM -f "bin/[o]xigraph-[^ ]* serve"
for _ in $(seq 1 60); do pgrep -f "bin/[o]xigraph-[^ ]* serve" >/dev/null || break; sleep 1; done
if pgrep -f "bin/[o]xigraph-[^ ]* serve" >/dev/null; then echo "Oxigraph is still running: nothing swapped" >&2; exit 1; fi
mv "$store" "$store.before-restore"; mv "$store.restored" "$store"; echo "store swapped"'
```

The platform restarts the application by itself in a few minutes. Query it, then remove `data/store.before-restore` the same way.
With `load`, remove from `data/store.loads.csv` the files loaded after the snapshot, before the swap, so they load again.

### Limits

- A store served read-write has no backup: the plan refuses `backup` with `writable`, because the copy can miss the latest writes without error.
- The application holds its own backup keys: whoever takes it over can delete the backups. Keep a copy elsewhere, for example with `restic copy`.

## Remote state on Cellar

The state stays in `examples/` by default, always encrypted. To keep it on Cellar, create a bucket with versioning and add `examples/backend.tf`:

```hcl
terraform {
  backend "s3" {
    key                         = "oxigraph.tfstate"
    endpoints                   = { s3 = "https://cellar-c2.services.clever-cloud.com" }
    region                      = "default"
    use_path_style              = true
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    use_lockfile                = true
  }
}
```

```bash
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...   # keys of the Cellar add-on of the state
tofu init -backend-config="bucket=<bucket of the state>"
```

## Destroy

```bash
cd examples
tofu apply -var force_destroy_data=true
tofu destroy -var force_destroy_data=true
```

Without `force_destroy_data` at the last apply, destroy stops before deleting anything.
With `dedicated_cellar`, destroy empties its bucket, datasets and backups included. A bucket given as `cellar` or `backup.repository` is never emptied.

The emptying step keeps the Cellar key it was made with, as a secret. After a new key, drop it from the state, `tofu state rm 'module.oxigraph.terraform_data.cellar_bucket_emptying[0]'`, then run `tofu apply`: no step runs, and the new step keeps the new key. A state made with `terraform_data.cellar_emptying` kept the key secret in clear, and a plan shows it: before the next apply, drop it, `tofu state rm 'module.oxigraph.terraform_data.cellar_emptying[0]'`.
