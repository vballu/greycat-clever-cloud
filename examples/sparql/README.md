# sparql: real datasets on the SPARQL extension

For anyone who wants to try the GreyCat SPARQL extension on real data: this example deploys it on a Linux application, then loads, queries and benchmarks EuroVoc or the French DBpedia.

It deploys GreyCat, the bridge (the public SPARQL endpoint) and the automation application (which runs the load and benchmark tools of `extensions/sparql`).

| Dataset | Size | Sort and load, on GreyCat 8.4.665 and a 3XL instance (16 cores, 32 GB) | Tutorial |
|---|---|---|---|
| EuroVoc | 4.2 million triples | under 2 minutes | [eurovoc/README.md](eurovoc/README.md): start here |
| French DBpedia | 343 million triples | about 3 hours | [dbpedia/README.md](dbpedia/README.md) |

Then: [queries to try](docs/queries-to-try.md), [reproducing the measurements](docs/reproducing.md), and [compare-oxigraph](compare-oxigraph/README.md) for a standalone Oxigraph.

## Prerequisites

- OpenTofu 1.10 or later, Python 3.13 or later, git, curl, jq.
- Clever Tools, logged in. `jq -er '.profiles[0].token' ~/.config/clever-cloud/clever-tools.json` prints your token, `.profiles[0].secret` your secret.
- This checkout clean, at a commit that a branch or tag of `code.repository` points to.
- A Cellar add-on for the datasets, created once. `tofu destroy` keeps it; remove it yourself with `clever addon delete <name> --org <ID of the organisation> --yes`.

  ```bash
  clever addon create cellar-addon <name> --org <ID of the organisation> --region <region> --plan S
  ```

## Deploy

```bash
cd examples/sparql
cp terraform.tfvars.example terraform.tfvars   # organisation, code, automate (cellar_id, cellar_bucket)
export TF_VAR_clever_token=... TF_VAR_clever_secret=... TF_VAR_state_passphrase=...
tofu init
tofu apply -var target=linux                   # cke is refused
```

| Variable | Default | Effect |
|---|---|---|
| `automate` | null | The automation application: `flavor`, `cellar_id`, `cellar_bucket`, `tasks`, `settings`. |
| `greycat_flavor`, `greycat_cache`, `bridge_flavor` | `M`, `2GB`, `M` | Sizes. The reference measurements run on 16 cores and 32 GB. |
| `triplestore_settings` | `{}` | Engine limits ([settings](../../extensions/sparql/docs/settings.md)). |
| `bridge_settings` | `{}` | Further settings of the bridge, such as `BRIDGE_CORS_ORIGIN` ([settings](../../extensions/sparql/docs/settings.md#bridge)). The example always sets `BRIDGE_UNION_DEFAULT_GRAPH` to `1`, which the benchmark queries need, and refuses it in `bridge_settings`. `BRIDGE_ENGINE` is refused while `benchmark` is set. A client rate such as `BRIDGE_CLIENT_REQUESTS_PER_MINUTE` also applies to the reader account of the benchmark: leave it unset for a benchmark run. |
| `public_domain`, `bridge_domain` | null | Public domains of GreyCat and the bridge. |
| `network_group` | `{}` | A new group, or `{ id = "ng_..." }`. |
| `backup` | off | Restic backups ([Backups](../../deploy/linux/docs/backups.md)). |
| `writer_username` | null | The bridge's write client account, such as `writer`: SPARQL updates on `/sparql` ([Write](#write-and-the-editor-account)). |
| `editor` | `false` | An Explorer account `editor` of role `full_admin`: every right of the triple store and of account administration ([Write](#write-and-the-editor-account)). |

## Query

```bash
printf 'user = "%s:%s"\n' "$(tofu output -raw reader_username)" "$(tofu output -raw reader_password)" | curl -sS --fail --max-time 60 -K - \
  --data-urlencode 'query=SELECT * WHERE { GRAPH ?g { ?s ?p ?o } } LIMIT 5' "$(tofu output -raw sparql_endpoint)"
```

`/sparql` runs Oxigraph's engine in the bridge; `/greycat/sparql` the engine written in GreyCat. The Explorer is at `<greycat_url>/explorer/`, as `admin` with `tofu output -raw admin_password`.

## Write, and the editor account

Both are off by default: the bridge refuses every update, and `admin` only reads in the Explorer. Turning writes on or off changes the settings of GreyCat and the bridge, so `tofu apply` restarts both; turning `editor` on or off restarts GreyCat.

To accept SPARQL updates, set `writer_username = "writer"` in `terraform.tfvars` and apply. The bridge takes updates from that account, and `tofu output -raw writer_password` gives its password. Whoever holds it can clear or drop any graph, the loaded datasets included. Its writes count against the bridge's write quota, 64 MiB a minute per client by default (`BRIDGE_WRITE_MIB_PER_MINUTE`).

```bash
printf 'user = "%s:%s"\n' "$(tofu output -raw writer_username)" "$(tofu output -raw writer_password)" | curl -sS --fail --max-time 60 -K - \
  -H 'Content-Type: application/sparql-update' \
  --data-binary 'INSERT DATA { GRAPH <urn:trial:notes> { <http://example.org/nantes> <http://example.org/note> "port city" } }' \
  "$(tofu output -raw sparql_endpoint)"
```

To get an Explorer account with every right, set `editor = true` and apply. Log in to the Explorer as `editor`, with the password from `tofu output -json account_passwords | jq -r .editor`. `admin` keeps its read-only `viewer` role.

`editor` has the role `full_admin`: every permission of the triple store (read, write, load, maintenance, revoke) and GreyCat's `admin` and `world`. It can create, change and remove accounts and reset their passwords (the `writer` password included, which writes without the bridge quota), load without any quota, back up and export the whole store, and give itself a session of up to ten years.

Setting either back to its default stops GreyCat from setting the account up at start, but leaves it in the storage with its last password and open sessions. Remove it on the instance with `bin/greycat call runtime::Identity::remove <account>`, along with any account `editor` created ("Remove an account turned off" in [operations.md](../../extensions/sparql/docs/operations.md#accounts-and-sessions)).

## Load a dataset

Downloads run on a work machine in a Clever Cloud region (for example a Linux application reached with `clever ssh`), never a laptop. Run `clever logout` there afterwards.
Each tutorial step sets `automate.tasks` and `automate.settings`, then runs `tofu apply -var target=linux`. The application runs its tasks and logs `task <name> done` (`clever logs --app <ID>`, IDs in `tofu output applications`).
After a step, set `tasks = []`. Between sessions, `automate = null` removes the billed application.

## Destroy

```bash
tofu apply -var target=linux -var force_destroy_data=true
tofu destroy -var target=linux
```

## Tests

```bash
uv run --locked pytest -n 4 -x --timeout=30
tofu init -backend=false && tofu validate && tofu test
```
