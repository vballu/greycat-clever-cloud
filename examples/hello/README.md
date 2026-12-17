# hello: sensors

For anyone who has just set up GreyCat: this small program checks that a deployment works, on `linux` or `cke`.

Sensors send readings with `sensors::record`; readers ask for a `sensors::summary`. Two accounts: `sensor` and `reader`.

## Prerequisites

- OpenTofu 1.10 or later, Python 3.13 or later, git, curl, jq, and kubectl for `cke`.
- Clever Tools, logged in. `jq -er '.profiles[0].token' ~/.config/clever-cloud/clever-tools.json` prints your token, `.profiles[0].secret` your secret.
- This checkout clean, at a commit that a branch or tag of `code.repository` points to.

## Deploy

```bash
cd examples/hello
cp terraform.tfvars.example terraform.tfvars   # organisation, code (repository and commit)
export TF_VAR_clever_token=... TF_VAR_clever_secret=... TF_VAR_state_passphrase=...
tofu init
tofu apply -var target=linux                   # or -var target=cke
```

| Variable | Default | Effect |
|---|---|---|
| `cluster_topology` | an `XL` cluster | `cke`: `{type="ALL_IN_ONE",flavor="M"}` is enough for a trial. Pass the same value to every later command. |
| `node_port` | 30880 | `cke`: the port of GreyCat on the node, reached from the cluster's Network Group at `greycat_private_url`. `null` on a cluster of several nodes: GreyCat through `kubectl port-forward` only. |
| `greycat_settings` | `{}` | Further `GC_*` and `GREYCAT_*` settings. |
| `backup` | off | `linux` only: restic backups ([Backups](../../deploy/linux/docs/backups.md)). |

## Call it

Set `URL`: `$(tofu output -raw greycat_url)` on `linux` with `public_domain`; `greycat_private_url` from the Network Group otherwise. On `cke`, run `umask 077; tofu output -raw kubeconfig > kubeconfig`, then `eval "$(tofu output -raw port_forward_command)"` in another terminal, and use `URL=http://127.0.0.1:18080`.

```bash
login() { jq -Rn --arg user "$1" '[$user, input]' | curl -sf --max-time 30 -X POST "$URL/runtime::Identity::login" --data-binary @- | jq -r .; }
call() { printf 'header = "Authorization: %s"\n' "$1" | curl -sf --max-time 30 -K - -X POST "$URL/$2" --data-binary "$3"; }

SENSOR_TOKEN=$(tofu output -json account_passwords | jq -r .sensor | login sensor)
call "$SENSOR_TOKEN" sensors::record '["kitchen","C",21.5]'

READER_TOKEN=$(tofu output -json account_passwords | jq -r .reader | login reader)
call "$READER_TOKEN" sensors::summary '["kitchen"]'
```

`summary` returns the count, minimum, maximum, mean and last reading. Readings beyond 1000 in absolute value (`SENSORS_VALUE_MAX`) are refused.

## Destroy

```bash
tofu apply -var target=linux -var force_destroy_data=true   # or target=cke
tofu destroy -var target=linux
```

## Tests

```bash
greycat test
tofu init -backend=false && tofu test
```
