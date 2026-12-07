# compare-oxigraph

For anyone who wants a reference engine next to the GreyCat SPARQL extension: this module deploys a standalone Oxigraph SPARQL server on Clever Cloud, to compare answers and response times.

One Linux application runs Oxigraph, with its store on an FS Bucket (a persistent file system add-on). Oxigraph has no accounts, so a password gate stands in front of it.
By default it answers inside a Network Group only. `public_access = true` adds a public domain, but never measure through it: the shared load balancers cut requests at 180 s.

## Prerequisites

| Tool | Version |
|---|---|
| OpenTofu | 1.10 or later |
| Python | 3.13 or later |
| curl | 7.75 or later |
| git | 2.34 or later |
| ssh-keygen | OpenSSH 8.1 or later, with `code.version` |
| Clever Tools | any, logged in with `clever login` |
| restic and the `oxigraph` command | to read a backup on your workstation |

## Deploy

Read the commit you deploy: its scripts run next to the application's secrets. The plan stops unless `code.commit` is the commit of this clean checkout and a branch or tag of `code.repository` points to it.

```bash
cd examples/sparql/compare-oxigraph/examples
cp terraform.tfvars.example terraform.tfvars   # organisation, code (repository, commit); public_access = true to query from your workstation
export TF_VAR_clever_token=... TF_VAR_clever_secret=... TF_VAR_state_passphrase=...   # clever login; passphrase of 16 characters or more
tofu init
tofu apply
```

Keep the passphrase in a password manager: it encrypts the state, which holds every password, and cannot be recovered.
You get `private_url`, and `oxigraph_url` with `public_access`.

## First query

The password reaches curl on its standard input, never on its command line:

```bash
if ! url="$(tofu output -raw oxigraph_url 2>/dev/null)"; then
  echo "no oxigraph_url: set public_access = true, or query from a member of the Network Group" >&2
else
  printf 'user = "%s:%s"\n' "$(tofu output -raw username)" "$(tofu output -raw password)" |
    curl --config - --max-time 60 \
      -H "Accept: application/sparql-results+json" \
      --data-urlencode "query=SELECT * WHERE { ?s ?p ?o } LIMIT 10" \
      "$url/query"
fi
```

Without `public_access`, send the same request to `<private_url>/query` from a member of the Network Group.
A new store answers no results. Loaded files go to named graphs: name the graph in the query, or set `union_default_graph`.

## Destroy

```bash
tofu apply -var force_destroy_data=true
tofu destroy -var force_destroy_data=true
```

## Documentation

- [Operations](docs/operations.md): loading, writing, the query page, logs, updates, backups and restore, destroy.
- [Settings](docs/settings.md): variables and outputs.
- [How it works](docs/how-it-works.md): start, gate, pinned tools, tests.
