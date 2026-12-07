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
| `public_domain`, `bridge_domain` | null | Public domains of GreyCat and the bridge. |
| `network_group` | `{}` | A new group, or `{ id = "ng_..." }`. |
| `backup` | off | Restic backups ([Backups](../../deploy/linux/docs/backups.md)). |

## Query

```bash
printf 'user = "%s:%s"\n' "$(tofu output -raw reader_username)" "$(tofu output -raw reader_password)" | curl -sS --fail --max-time 60 -K - \
  --data-urlencode 'query=SELECT * WHERE { GRAPH ?g { ?s ?p ?o } } LIMIT 5' "$(tofu output -raw sparql_endpoint)"
```

`/sparql` runs Oxigraph's engine in the bridge; `/greycat/sparql` the engine written in GreyCat. The Explorer is at `<greycat_url>/explorer/`, as `admin` with `tofu output -raw admin_password`.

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
