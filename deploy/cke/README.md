# GreyCat on a CKE cluster

This page is for anyone who deploys GreyCat on CKE (Clever Kubernetes Engine): it gives the command, the settings, the day-to-day tasks and the limits.

The module creates:

- a CKE cluster `<name>-k8s`, unless you give one in `cluster`;
- in the namespace `greycat`, one GreyCat pod with its data on a Ceph volume, the Secrets of the accounts, a NodePort Service that publishes GreyCat on port `node_port` of the node, and a NetworkPolicy that lets in the cluster's Network Group only ([Network access](#network-access)).

CKE gives every cluster a Network Group of its own. Its member `kubernetes-apiserver_<ID>`, for the cluster `kubernetes_<ID>`, has the node as its peer. Link the applications that use GreyCat to that group (the `network_group` output), for example with the `networkgroups` attribute of `clevercloud_linux`. They reach GreyCat at `greycat_private_url`: `http://kubernetes-apiserver_<ID>.m.<group ID>.cc-ng.cloud:<node_port>`. The platform keeps the group up to date when an application restarts.

A NodePort serves a cluster of one node only: the module refuses `node_port` with a `node_group` or a `replication_factor` above 1, and with a cluster given in `cluster` that is not ALL_IN_ONE with a replication factor of 1 or that lists more than one node. A cluster of several nodes with a NodePort is not supported and was not tested. With `node_port = null`, the Service is a ClusterIP, the NetworkPolicy lets nothing in through the network, `network_group` and `greycat_private_url` are null, and you reach GreyCat through `kubectl port-forward`: any topology then works.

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

The state holds the cluster's administrator credentials, the passwords of the accounts, and the Clever Cloud token and secret (in the query that reads the cluster's Network Group): keep it encrypted, never in a repository.

## Settings

The settings shared with [deploy/linux](../linux/README.md) mean the same thing. The main ones specific to CKE:

| Variable | Default | Meaning |
|---|---|---|
| `cluster` | `{}` (created) | `{ id, kubeconfig }` to use an existing cluster. |
| `cluster_topology` | `ALL_IN_ONE`, `XL` | Cluster type and size. A change replaces the cluster and its volumes. |
| `node_group` | none | `{ flavor, size }` adds worker nodes. |
| `greycat_cpu`, `greycat_memory_request`, `greycat_memory_limit` | `2`, `4Gi`, `6Gi` | The pod's resources. The cache must fit under the limit. |
| `volume_size` | `20Gi` | The data volume. It can grow, never shrink. |
| `node_port` | `30880` | The port of GreyCat on the node, from 30000 to 32767. Give each installation in one cluster its own. `null`: no NodePort, GreyCat through `kubectl port-forward` only. |

`variables.tf` describes the others (`namespace`, `storage_class`, `base_image`, `greycat_start_seconds`).

Outputs: `network_group` (the cluster's Network Group, null without `node_port`), `greycat_private_url` (GreyCat's address in it, null without `node_port`), `admin_password` and `account_passwords`, `kubeconfig` (sensitive), `port_forward_command`, and what was deployed.

## Operations

| Task | How |
|---|---|
| Reach GreyCat from an application | Link the application to the `network_group` output, then call `greycat_private_url`. |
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

## Network access

Checked on a cluster of one ALL_IN_ONE node, with an application of the cluster's group and pods of the cluster:

| From | To | Result | What decides |
|---|---|---|---|
| The Internet | `node_port` on the public addresses of the node and of the cluster's API | Refused | The platform: the node has no public address of its own. |
| Another Clever Cloud instance, through the platform network of the node | `node_port` | No connection, with or without the NetworkPolicy | The platform. |
| A member of the group | GreyCat on `node_port` | Answers | The NetworkPolicy lets the group's range in. |
| A member of the group | Every other port the node listens on in the group: the kubelet (10250), Cilium (4240, 10256), every NodePort of every namespace | Answers; the kubelet with its own authentication (401 without credentials) | Nothing: the NetworkPolicy covers the GreyCat pod only. |
| A pod of the cluster | GreyCat at `greycat_private_url`: `node_port` on the node's address in the group, which the domain name resolves to inside the pod | No connection (the attempt times out) | The NetworkPolicy. |
| A pod of the cluster | GreyCat at its pod address or through the Service `greycat` | No connection | The NetworkPolicy. No setting lets the pods of the cluster in. |
| A pod on the host network, a process of the node, the probes of the kubelet | GreyCat | Answers | Cilium lets in the node itself, whatever the policy. |
| A pod of the cluster | Any port that a member of the group listens on | Answers, from the node's address in the group | Nothing. |

So:

- All installations of a cluster share its group. An application linked for one installation reaches the NodePort of another, and only the GreyCat accounts of that other installation protect it.
- Every workload of the cluster reaches every member of the group. Link only applications whose ports you are ready to open to the cluster.

## Upgrade from a version with the WireGuard gateway

On an installation that has a WireGuard gateway, the apply removes the gateway pod, its Secret, and its external peer and parent member, with the current Clever Cloud credentials and kubeconfig. The peer removed is the one labelled `<name>-gateway` whose address and public key are those of the Secret `gateway-wireguard` of the namespace, in whichever Network Group of the organisation holds it. Without that Secret, no peer is removed, and a peer of the same label with another address or key stays. It leaves the group that the gateway joined in place: OpenTofu forgets it. A peer named with `gateway.peer_name` is not found: remove it by hand (`clever ng`).

To upgrade with the shortest interruption, from the apply to the restart of each application, take these steps in this order:

1. Link each application that reaches GreyCat to the cluster's Network Group as well (`clever ng link <application> <group>`; the group of the cluster is `networkGroupId` of `clever k8s get <cluster ID> -F json`). An application can be a member of several groups, so it still reaches the gateway.
2. Remove `network_group`, `gateway` and `late_members` from the module block, and stop reading the output `gateway_peer_id`. Drop from the state the resources that kept secrets in clear. First list them, `<module>` being the address of the module, such as `module.cke[0]`:

   ```bash
   tofu state list | grep -E '\.terraform_data\.(gateway_peer\[0\]|namespace|objects)$'
   ```

   Then drop those it lists, and only those: `gateway_peer[0]` is missing when the installation had `network_group = null`.

   ```bash
   tofu state rm '<module>.terraform_data.gateway_peer[0]' '<module>.terraform_data.namespace' '<module>.terraform_data.objects'
   ```

   Then apply: it applies the manifest again, keeps the kubeconfig of the namespace as a secret, removes the gateway, and shows no secret. From this apply, the gateway is gone.
3. Set the GreyCat address of each application to `greycat_private_url`, and restart it. GreyCat answers it again from that restart.
4. Unlink the applications from the group that the gateway joined. If the module created that group (`<name>-network`), delete it: `clever ng delete <name>-network`.

This order was checked from version 1.3.0, on a cluster of one ALL_IN_ONE node, with an application linked to the gateway's group: it answered 200 again from the restart of step 3. The removal of the gateway was checked with a second Network Group holding an external peer of the same label, `<name>-gateway`, at another address and with another key: the apply removed the gateway's peer and parent member from the gateway's group, and kept the other peer. The output of `tofu state rm` and of the apply was searched for the Clever Cloud token and its secret, the passwords of the accounts (as they are and in base64), the client key of the kubeconfig and the private key of the gateway: it held none.

In another order, the interruption is longer:

- An application that is not linked to the cluster's group at step 3 has no route to `greycat_private_url` until it is.
- An application that still uses the gateway's address after step 2 loses GreyCat until step 3.

An application that a root module links through the `network_group` output, such as the loader of `examples/metrics`, moves to the cluster's group and to `greycat_private_url` in the same apply, and restarts with them. This move of the loader was not checked on a real installation.

Without the `tofu state rm`, the plan shows what those resources kept: the Clever Cloud token and its secret, the kubeconfig, and the passwords of the accounts in the manifest. Do not keep that output: run the plan in a terminal, not in a job whose logs are kept. If it was kept, renew what it holds: log in again (`clever login`) and revoke the old token in the console, and give the accounts new passwords with `tofu apply -replace='<module>.random_password.admin' -replace='<module>.random_password.account["<account>"]'`. This was checked for `admin` once: the apply restarted GreyCat with the new password, GreyCat accepted it and refused the old one, and the output showed neither.

Two kinds of installation need a setting of their own:

- With a `node_group` (or a `replication_factor` above 1), set `node_port = null`: the module refuses a NodePort there, and applications then have no path to GreyCat, which stays reachable through `kubectl port-forward` only.
- An installation that had `network_group = null` keeps no network access with `node_port = null` only. Without it, it gets the default NodePort, 30880.
- With `deploy/cke/standalone`, a `network_group`, `gateway` or `late_members` left in `terraform.tfvars` only brings a warning of OpenTofu about an undeclared variable: the installation gets the default NodePort all the same. Remove them.

## Destroy

```bash
tofu apply -var force_destroy_data=true
tofu destroy -var force_destroy_data=true
```

Never skip the apply. On a state made by version 1.3.0 and not yet applied with this version, a destroy alone removes the namespace step of that state without running its deletion, which this version no longer holds: it reports success, and the namespace and its volume stay.

## Limits and troubleshooting

| Limit or symptom | What to know |
|---|---|
| One pod, no public access. | The volume takes one pod at a time. Use the cluster's Network Group or `kubectl port-forward`. |
| A client refuses `greycat_private_url`. | Its host name, `kubernetes-apiserver_<ID>.m.<group ID>.cc-ng.cloud`, holds underscores, which some clients refuse, such as Java's `java.net.URI` and the clients built on it. curl and Python accept it, but not curl built with c-ares, such as that of the `curlimages/curl` image. For such a client, resolve the name first and use the node's address in the group, which stays the same as long as the node does. |
| `node_port` is refused with several nodes. | The Service answers only on the node that runs GreyCat (`externalTrafficPolicy: Local`, which keeps the caller's address for the NetworkPolicy), and the member's domain name points to its peers. Set `node_port = null` on such a cluster. |
| A new cluster: the apply waits for its Network Group. | CKE makes the group, its member and the node some time after the cluster. For a cluster that is not ACTIVE yet, or was created less than 30 minutes ago, reading them waits 600 s at most, then applying the manifest waits 600 s at most for the API. Any other cluster is not waited for: the plan fails at once, with the cause that kubectl gives, such as a kubeconfig it cannot use. The wait is tested with a simulated API and kubectl only, not checked on a real cluster. |
| A plan fails: the cluster has 2 nodes. | While the platform replaces the machine of the node, the old node and the new one can both show for a while. Plan again once the old node is gone (`kubectl get nodes`). |
| Switching an installation from a NodePort to `node_port = null`. | The apply turns the Service into a ClusterIP and removes the ingress of the NetworkPolicy, without restarting GreyCat; `kubectl port-forward` keeps working. Checked once on a cluster of one ALL_IN_ONE node. |
| Destroy stops on HTTP 404 after the cluster was deleted by hand. | Every plan reads the cluster's Network Group, and the deletion of the namespace waits for its API. First check that the cluster is really gone: `clever k8s get <cluster ID> -o <organisation>` must answer that it is not found. A 404 from a wrong organisation or token would otherwise leave a running cluster, still billed, out of the state. Then, since the cluster took the volume and every object of the module with it, drop the module from the state, `tofu state rm 'module.<name>'`, and destroy the rest of your root with `tofu destroy -refresh=false`. This recipe was checked with OpenTofu against a simulated module, not on a real cluster. |
| Destroy cannot delete the namespace: its kubeconfig was revoked or rotated. | The deletion step keeps the kubeconfig it was made with, as a secret. Drop it from the state, `tofu state rm '<module>.terraform_data.namespace_deletion'`, then apply: the new step keeps the current kubeconfig, and nothing runs. Never `-replace` this step: its replacement runs the deletion of the namespace and its volume when `force_destroy_data` is true. |
| The apply fails on `gateway-cleanup`. | The removal of the gateway uses the current Clever Cloud credentials and kubeconfig. Fix the cause it gives, then apply again: the step runs again until it succeeds once. To remove the gateway by hand instead, remove the peer and its parent member with `clever ng`, and delete the Deployment and the Secret `gateway-wireguard` of the namespace. |
| Starts take minutes. | Each start installs GreyCat and runs the tests. It needs Internet access. |
| A change made by hand in the cluster stays. | OpenTofu does not track the Kubernetes objects. |
