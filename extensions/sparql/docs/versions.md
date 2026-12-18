# Versions

This page is for contributors who release the repository: it gives the versioning rules and the change log.

## Rules

| Rule | Detail |
|---|---|
| Tag | `v<major>.<minor>.<patch>`, an annotated tag signed with an SSH key. A published tag never moves. |
| Major, minor, patch | Major: a new capability or a breaking change. Minor: an addition, or a "Changed" line, that breaks no deployment. Patch: fixes only. |
| Scope | One version covers the whole repository but `tools/`, which holds operator tools outside the product: they carry no version. Deploy GreyCat's program, the bridge and the tools of the SPARQL extension from one commit, never while a sorted load runs. |
| When | After a green full run of `scripts/verify.sh`, with everything committed and merged into `main`. |
| Change log | Each batch of work adds a line under "Next version"; the section takes its title when the tag is created. A change in `tools/` has no line, unless it asks users of the product to act. |

A version title is `Version <major>`, then the release date for later releases of the same major, then "second release" and so on when the dated title is taken. The full number is on the first line of the section, as the tag.

## Change log

Newest first.

## Version 2

Tag `v2.0.0`.

- Changed, breaking: on CKE (`deploy/cke`), applications reach GreyCat through the Network Group that CKE gives each cluster, which the platform keeps up to date when a member restarts. The WireGuard gateway is removed: after a member restarted, it no longer reached that member until the next apply.
- Added: `node_port`, in `deploy/cke`, `examples/hello` and `examples/metrics`: the port of GreyCat on the node, 30880 by default, from 30000 to 32767. `null`: no NodePort, GreyCat reached through `kubectl port-forward` only.
- Changed: a NetworkPolicy lets in the range of addresses of the cluster's group only. The pods of the cluster no longer reach the Service `greycat`, and no setting lets them in.
- Changed: a NodePort serves a cluster of one node only. The module refuses it with a `node_group`, a `replication_factor` above 1, or a cluster given in `cluster` that is not ALL_IN_ONE with a replication factor of 1 or that lists more than one node. A cluster of several nodes with a NodePort is not supported and was not tested: set `node_port = null` there.
- Changed: the output `network_group` is the cluster's group, and `greycat_private_url` is `node_port` at the domain name of the group's member `kubernetes-apiserver_<ID>` (the cluster being `kubernetes_<ID>`). Both are null with `node_port = null`.
- Removed: the settings `network_group`, `gateway` and `late_members`, and the output `gateway_peer_id`, of `deploy/cke`.
- Changed: every member of the cluster's group reaches every port the node listens on in it (the kubelet, Cilium, the NodePorts of every installation of the cluster), and every pod of the cluster reaches every member ([deploy/cke/README.md](../../../deploy/cke/README.md#network-access)).
- Changed: `examples/metrics`: the loader on `cke` joins the cluster's group, and needs a `node_port`.
- Changed: no plan shows the secrets that a step keeps for its destroy step any more: the kubeconfig and the passwords of the accounts in `deploy/cke`, the Cellar key secret of the backups of `deploy/linux` and of the bucket of `compare-oxigraph`.
- Changed: the Warp 10 extraction of the metrics example (`examples/metrics/extract/`) moves to `tools/metrics-extract/`, outside the product; [its README](../../../tools/metrics-extract/README.md) says what it does.

To upgrade `deploy/linux` and the SPARQL extension, deploy as usual: the store of version 1.3.0 opens as it is. With backups on the Cellar add-on of `deploy/linux`, first drop the step that kept the key secret in clear from the state, if `tofu state list` shows it, or the plan shows it: `tofu state rm '<module>.terraform_data.backup_emptying[0]'`, `<module>` being the address of the module, such as `module.linux[0]`. With `compare-oxigraph`, the same for `module.oxigraph.terraform_data.cellar_emptying[0]`.

To upgrade `deploy/cke`, with the shortest interruption, from the apply to the restart of each application ([deploy/cke/README.md](../../../deploy/cke/README.md#upgrade-from-a-version-with-the-wireguard-gateway)):

1. Link the applications that use GreyCat to the cluster's Network Group as well.
2. Remove `network_group`, `gateway` and `late_members`. Drop from the state the steps that kept secrets in clear: list them first with `tofu state list`, then `tofu state rm` those listed among `<module>.terraform_data.gateway_peer[0]`, `<module>.terraform_data.namespace` and `<module>.terraform_data.objects` (the gateway peer is missing after `network_group = null`). Then apply: it removes the gateway and its peer, and leaves the group the gateway joined.
3. Switch the applications to `greycat_private_url`, and restart them.
4. Unlink them from the group the gateway joined, and delete `<name>-network` if the module created it.

Apply once with this version before any destroy: a destroy with this version of a state that was never applied with it removes the namespace step of version 1.3.0 without running its deletion, and reports success while the namespace and its volume stay. An application switched before it is linked, or still on the gateway's address after the apply, stays without GreyCat longer. An installation with a `node_group` sets `node_port = null`, and its applications then have no path to GreyCat. One that had `network_group = null` keeps no network access with `node_port = null` only, and otherwise gets the default NodePort. Without the `tofu state rm` of step 2, the plan shows the Clever Cloud token, its secret, the kubeconfig and the passwords of the accounts: keep its output out of kept logs, or renew them ([deploy/cke/README.md](../../../deploy/cke/README.md#upgrade-from-a-version-with-the-wireguard-gateway)).

To keep extracting metrics, move your `organisations.toml` from `examples/metrics/extract/` to `tools/metrics-extract/`: left at the old place, git ignores it. Run the commands from `tools/metrics-extract`. The plans and the journal under `work/metrics-export` resume as they are, at the default rate of 60 points per series and hour: give their organisations no entry in `[points_per_series_hour]` until they end.

To go back to version 1.3.0:

- `deploy/cke`: first delete the NetworkPolicy, `kubectl -n <namespace> delete networkpolicy greycat`: the manifest of version 1.3.0 does not hold it, kubectl apply keeps it, and it would refuse the gateway pod. Then deploy version 1.3.0 with its settings: it makes a group `<name>-network` again, with a gateway; link the applications to that group, and give them its `greycat_private_url`. The steps of this version leave the state without running anything (no namespace is deleted), and the Service goes back to a ClusterIP.
- `deploy/linux`, `compare-oxigraph` and the SPARQL extension: deploy version 1.3.0. The store is the same. Version 1.3.0 keeps the Cellar key secret in the input of its emptying step again, and its plans show it again.
- `tools/metrics-extract`: move `organisations.toml` back to `examples/metrics/extract/`.

These steps back were checked with OpenTofu only, on simulated modules, not on a real installation.

## Version 1, 9 December 2026, second release

Tag `v1.3.0`.

- Added: each graph keeps, for each predicate, the set of its distinct resource objects, up to 4,096 ([data-model.md](data-model.md#object-sets)). On `/greycat/sparql`, `SELECT DISTINCT ?o WHERE { ?s <p> ?o }`, such as `SELECT DISTINCT ?t WHERE { ?s a ?t }`, answers from it with or without `LIMIT`, instead of reading every triple of the predicate; `/sparql` (embedded Oxigraph) reads the triples. A set stops answering, and the query reads the triples again, beyond 4,096 objects, once the predicate has a literal object, and from the first removal one by one of a triple of the predicate: in a graph loaded in bulk until the sets are loaded again, in a graph written one by one until `CLEAR`. Each triple added to a graph that keeps sets costs one more lookup. A graph created or cleared from now on keeps its sets from the start; a graph loaded in bulk gets them by a pass of the loader, refused on a graph that received or lost triples one by one since its sorted set until it is proved against a sort of what it holds now ([operations.md](operations.md#object-sets-on-a-graph-already-loaded)). `verify.py` compares the sets with the triples; `load_api::stats` gives `objects_indexed`, `load_api::objects_of` a set.
- Changed: every full sort of `bulk_sort` also builds the object sets (`objects.gz`), one more reading of the values and the links (171 s on French DBpedia, [measurements.md](measurements.md#object-sets)); `SORT_OBJECTS_ONLY=1` builds them alone for a sorted set made before. `bulk_load` loads them by default when the sorted set has them (`LOAD_OBJECTS=0` leaves them out, `RELOAD_OBJECTS=1` empties and reloads them), and stops on a graph edited one by one since its sorted set while the sets of the graph are not complete: relaunching it on such a graph then needs `LOAD_OBJECTS=0`. The tools of this version need the GreyCat program of this version: upgrade both together.
- Changed: on `/greycat/sparql`, an OPTIONAL group of one triple pattern whose own filters hold `EXISTS` or `NOT EXISTS` is asked with the values already found when it runs no word search and a single row is found so far or its subject or its object is bound in every row; its filters are judged on the merged solution. Any other such group is read once alone, then joined. Asked row by row, it costs one lookup per row instead of one reading: more work when the group matches few rows and many rows come in. The class hierarchy query of Sparklis reads only the classes shown.

On `/greycat/sparql`, without `ORDER BY`, the rows of `SELECT DISTINCT ?o WHERE { ?s <p> ?o }` read from a set, and of a query with such an OPTIONAL asked row by row, may come in another order than in version 1.2.0, and a `LIMIT` or `OFFSET` may return other rows.

To upgrade, take a backup ([operations.md](operations.md#backup-and-restore)), then deploy. The store of version 1.2.0 (the same as that of 1.1.0) opens as it is, with nothing to run: its graphs answer from their triples until they get their sets. To go back, deploy version 1.2.0 on the same store: it drops the sets of every graph, which this version then gets back only by a pass for a graph loaded in bulk, after a proof for a graph edited meanwhile, and by `CLEAR` and a rewrite, or a new graph, for a graph written one by one.

## Version 1, 9 December 2026

Tag `v1.2.0`.

- Added: in `examples/sparql`, `bridge_settings` gives the bridge further settings, beside `BRIDGE_UNION_DEFAULT_GRAPH=1` that the example keeps.
- Changed: on `/greycat/sparql`, a group of the query (in braces, a UNION branch, the group of an OPTIONAL or of a GRAPH) that holds more than triple patterns (a VALUES, UNION, GRAPH, nested group, BIND or FILTER) is asked about the resources already found, instead of being read over the whole graph first, when a single row is found so far or every row gives the resource the group starts from ([sparql-guide.md](sparql-guide.md#what-the-native-engine-reads-first)). The label lookups of Sparklis and the element and image queries of Graph Explorer and Reactodia read only the resources asked for. The filters of the group of an OPTIONAL still read the rows found so far, and a group with a word search whose words come from a variable keeps the previous rule. A group that version 1.1.0 read once is then asked once for each row: with many rows and a group that holds few triples, it may read more from storage than one reading of the group.
- Changed: on `/greycat/sparql`, a `VALUES` of 1,000 rows at most that names the resources a query starts from is joined first, wherever it is written in its group or after the query ([sparql-guide.md](sparql-guide.md#what-the-native-engine-reads-first)). The links queries of Graph Explorer and Reactodia, which write their `VALUES` after the pattern, read only the resources asked for.
- Changed: on `/greycat/sparql`, a `SELECT` under a `LIMIT`, and an `ASK`, read only as far as the rows they need, also with `DISTINCT`, `OFFSET`, a `FILTER`, a `BIND`, a `UNION`, or a path before the first pattern: they read in rounds, twice as far each time. When a word search is read before the pattern cut, the query is read whole, once, as before. The neighbours and class instances queries of Graph Explorer and Reactodia read the links of a resource, or the instances of a class, only as far as their `LIMIT`. A query that has fewer rows than its `LIMIT` does two to three times the work of one reading, with the same memory at its highest, and so does an `ASK` that answers false although its first pattern matches triples: the risk is the time limit ([sparql-guide.md](sparql-guide.md#limit-on-the-native-engine)).

On `/greycat/sparql`, without `ORDER BY`, rows may come in another order than in version 1.1.0, and a `LIMIT` or `OFFSET` may return other rows, also in a subquery inside an update.

## Version 1, 8 December 2026, second release

Tag `v1.1.0`.

- Added: in `examples/sparql`, `writer_username` opens SPARQL updates through the bridge, with the password in the `writer_password` output.
- Added: an Explorer account `editor` of role `full_admin` (every permission of the triple store and GreyCat's account administration), set up by `editor = true` in `examples/sparql` and `extensions/sparql/deploy`, its password then in the `account_passwords` output, or by the setting `GC_EDITOR_PASSWORD` for a run with `hooks/project.sh`; `admin` keeps its read-only role.

## Version 1, 8 December 2026

Tag `v1.0.1`.

- Fixed: on a busy Linux machine, the launcher's check that GreyCat holds its port no longer slows its start.
- Fixed: the Explorer section of [greycat.md](../../../docs/greycat.md) shows screenshots from a deployment, and says what the Performance page needs to show figures.

## Version 1

Tag `v1.0.0`.

- Added: the first version. GreyCat on Clever Cloud in one repository: a Linux runtime with an FS Bucket, or a CKE cluster with a Ceph volume, each deployable alone in one command; the hello, metrics and sparql examples; and the SPARQL extension, a SPARQL 1.1 triple store on GreyCat with two engines (Oxigraph inside the bridge, and a native GCL engine), password accounts and Biscuit tokens, federated queries, bulk loading with verification, word search, a write quota per client, backup and restore, and monitoring endpoints. What the triple store does is described in [overview.md](overview.md).

Tested with GreyCat 8.4.666, Explorer 8.4.133, `pyoxigraph` 0.5.13, Rust 1.95 or later and Python 3.15.
