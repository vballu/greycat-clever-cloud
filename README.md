# GreyCat on Clever Cloud

This repository is for anyone who wants to run GreyCat on Clever Cloud: it deploys a GreyCat program with one OpenTofu command.

GreyCat is a graph and time-series database. You write a program in GCL, its language, and GreyCat serves the program's functions over HTTP.

| Folder | What it is |
|---|---|
| [`deploy/linux`](deploy/linux/README.md) | GreyCat on a Clever Cloud Linux application, its data on an FS Bucket (a network file system). |
| [`deploy/cke`](deploy/cke/README.md) | GreyCat in one pod on CKE (Clever Kubernetes Engine), its data on a Ceph volume. |
| [`deploy/launcher`](deploy/launcher/README.md) | The scripts both use to build and start a GCL program. |
| [`extensions/sparql`](extensions/sparql/README.md) | Turns GreyCat into an RDF triple store that answers SPARQL queries. Linux only. |
| [`examples/hello`](examples/hello/README.md) | A small sensors program. Try it first. |
| [`examples/metrics`](examples/metrics/README.md) | Time series with synthetic data. |
| [`examples/sparql`](examples/sparql/README.md) | The SPARQL extension with real datasets. |
| [`tools/metrics-extract`](tools/metrics-extract/README.md) | Not part of the product: extracts the Warp 10 metrics of Clever Cloud organisations into Cellar, for the loader of `examples/metrics`. |

## Deploy an example

You need OpenTofu, Python 3.13 or later, git, curl, jq, and kubectl for `cke`. Log in once with `clever login`.

```bash
cd examples/hello                               # or metrics, sparql
cp terraform.tfvars.example terraform.tfvars   # organisation, code, sizes; never a secret
export TF_VAR_clever_token=$(jq -er '.profiles[0].token' ~/.config/clever-cloud/clever-tools.json)
export TF_VAR_clever_secret=$(jq -er '.profiles[0].secret' ~/.config/clever-cloud/clever-tools.json)
export TF_VAR_state_passphrase=...             # encrypts the OpenTofu state; keep it safe
tofu init
tofu apply -var target=linux                   # or target=cke (hello and metrics only)
```

To remove it, allow the deletion of the data, then destroy:

```bash
tofu apply -var target=linux -var force_destroy_data=true
tofu destroy -var target=linux
```

With `sparql`, the Cellar add-on that holds the datasets stays: you created it, so you delete it.

## Read next

- The example's README: how to call the program.
- [The SPARQL extension](extensions/sparql/docs/overview.md).
- [How GreyCat works](docs/greycat.md).
- [CONTRIBUTING.md](CONTRIBUTING.md): changing the repository and running the tests.

```
deploy/       launcher/, linux/, cke/ (linux/ and cke/ each have standalone/ to deploy them alone)
extensions/   sparql/: engine, HTTP bridge, loader, module, docs
examples/     hello/, metrics/, sparql/
tools/        metrics-extract/: operator tool, outside the product
docs/         GreyCat and verification
scripts/      test driver, git hooks, continuous integration
```
