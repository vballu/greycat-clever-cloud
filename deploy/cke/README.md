# GreyCat on a CKE cluster

This page is for anyone who deploys GreyCat on CKE (Clever Kubernetes Engine): it gives the command, the settings, the day-to-day tasks and the limits.

The module creates:

- a CKE cluster `<name>-k8s`, unless you give one in `cluster`;
- in the namespace `greycat`, one GreyCat pod with its data on a Ceph volume, a Service on port 8080 and the Secrets of the accounts;
- a Network Group `<name>-network`, with a WireGuard gateway pod that lets its members reach GreyCat.

At each start, the pod fetches this repository at `code.commit`, builds the program with the [launcher](../launcher/README.md), runs the GCL tests and starts GreyCat. The apply waits until GreyCat is ready.

## Deploy

```bash
cd deploy/cke/standalone
cp terraform.tfvars.example terraform.tfvars   # organisation, code (repository and commit)
export TF_VAR_clever_token=... TF_VAR_clever_secret=... TF_VAR_state_passphrase=...
tofu init
tofu apply
```

Without `program`, it runs `examples/hello`. To use the module from your own root, copy `module "cke"` from `examples/hello/main.tf`. You need OpenTofu 1.10 or later, Python 3.13 or later, git, ssh-keygen, kubectl, curl, and `sha256sum` or `shasum`.

The state holds the cluster's administrator credentials: keep it encrypted, never in a repository.

## Settings

The settings shared with [deploy/linux](../linux/README.md) mean the same thing. The main ones specific to CKE:

| Variable | Default | Meaning |
|---|---|---|
| `cluster` | `{}` (created) | `{ id, kubeconfig }` to use an existing cluster. |
| `cluster_topology` | `ALL_IN_ONE`, `XL` | Cluster type and size. A change replaces the cluster and its volumes. |
| `node_group` | none | `{ flavor, size }` adds worker nodes. |
| `greycat_cpu`, `greycat_memory_request`, `greycat_memory_limit` | `2`, `4Gi`, `6Gi` | The pod's resources. The cache must fit under the limit. |
| `volume_size` | `20Gi` | The data volume. It can grow, never shrink. |
| `gateway` | port `50500` | The WireGuard gateway. Keep `port` between 50000 and 50999: outside, the platform caps UDP traffic. |

`variables.tf` describes the others (`namespace`, `storage_class`, `base_image`, `late_members`, `greycat_start_seconds`).

Outputs: `greycat_private_url` (the gateway's address), `admin_password` and `account_passwords`, `kubeconfig` (sensitive), `port_forward_command`, and what was deployed.

## Operations

| Task | How |
|---|---|
| Reach GreyCat from your machine | `umask 077; tofu output -raw kubeconfig > kubeconfig`, run the `port_forward_command` output, then open `http://127.0.0.1:18080/explorer/` as `admin`. |
| Deploy a new version | Check out the new commit, set `code.commit` to it, then apply. |
| Grow the volume | Raise `volume_size`, then apply. |
| Restore an archive from the volume | Set `greycat_settings = { GC_MAINTENANCE = "restore", GC_RESTORE_URL = "file:///data/store/backups/<archive>" }` and apply. Once restored, remove both and apply again. |
| Back up | GreyCat writes archives to `/data/store/backups`. Nothing copies them off the cluster. |

<details>
<summary>Restore from a signed link (an archive in Cellar)</summary>

A signed link is a secret, so it goes in the Secret `greycat-restore`, never in `greycat_settings`:

```bash
kubectl -n <namespace> create secret generic greycat-restore --from-env-file=<file of mode 0600 with GC_MAINTENANCE=restore and GC_RESTORE_URL=...>
kubectl -n <namespace> rollout restart statefulset greycat
```

Once restored, delete the Secret (`kubectl -n <namespace> delete secret greycat-restore`) and restart again.

</details>

## Destroy

```bash
tofu apply -var force_destroy_data=true
tofu destroy -var force_destroy_data=true
```

## Limits and troubleshooting

| Limit or symptom | What to know |
|---|---|
| The gateway answers "No route to host". | A member of the Network Group restarted. Run `tofu apply`. |
| Members reach GreyCat by IP address only. | The cluster cannot join a Network Group, so the gateway joins as a peer, which has no DNS name. |
| One pod, no public access. | The volume takes one pod at a time. Use the gateway or `kubectl port-forward`. |
| Starts take minutes. | Each start installs GreyCat and runs the tests. It needs Internet access. |
| A change made by hand in the cluster stays. | OpenTofu does not track the Kubernetes objects. |
