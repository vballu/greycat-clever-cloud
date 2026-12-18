# Tests of the module with simulated providers: nothing is created and no API is called.
# Every run is a plan: the local-exec steps, which call kubectl and Clever Cloud, never run in the tests.
# Values below are fake test values, not secrets.

mock_provider "clevercloud" {
  mock_resource "clevercloud_kubernetes" {
    defaults = { id = "kubernetes_01TESTCLUSTER0000000000000000", kubeconfig = "apiVersion: v1\nkind: Config\n" }
  }
  mock_resource "clevercloud_kubernetes_nodegroup" {
    defaults = { id = "nodegroup_00000000-0000-0000-0000-000000000003" }
  }
}

# One result for every external data source: the commit and the tag of the code, and the Network Group of the cluster.
mock_provider "external" {
  mock_data "external" {
    defaults = { result = {
      commit  = "0123456789abcdef0123456789abcdef01234567"
      tag     = "fedcba9876543210fedcba9876543210fedcba98"
      id      = "ng_00000000-0000-0000-0000-000000000008"
      network = "10.105.0.0/16"
      domain  = "kubernetes-apiserver_01TESTCLUSTER0000000000000000.m.ng_00000000-0000-0000-0000-000000000008.cc-ng.cloud"
    } }
  }
}

mock_provider "random" {
  mock_resource "random_password" {
    defaults = { result = "testgeneratedvalue0123456789abcdefghijklmnopqrstu" }
  }
}

variables {
  organisation  = "orga_00000000-0000-0000-0000-000000000001"
  clever_token  = "test-oauth-token"
  clever_secret = "test-oauth-secret"
  code = {
    repository = "https://git.example.test/greycat-clever-cloud.git"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
  program    = { folder = "examples/hello" }
  accounts   = { sensor = "sensor", reader = "reader" }
  admin_role = "reader"
}

run "defaults" {
  command = plan

  assert {
    condition     = clevercloud_kubernetes.this[0].name == "greycat-k8s" && clevercloud_kubernetes.this[0].persistent_storage
    error_message = "The module creates the cluster <name>-k8s, with the CSI driver of the persistent volumes."
  }
  assert {
    condition     = clevercloud_kubernetes.this[0].topology.type == "ALL_IN_ONE" && clevercloud_kubernetes.this[0].topology.flavor == "XL" && clevercloud_kubernetes.this[0].topology.replication_factor == 1
    error_message = "The default cluster is one ALL_IN_ONE XL machine."
  }
  assert {
    condition     = length(clevercloud_kubernetes_nodegroup.this) == 0
    error_message = "No node group by default."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.kind] == ["Namespace", "Secret", "Secret", "ConfigMap", "PersistentVolumeClaim", "StatefulSet", "NetworkPolicy", "Service"]
    error_message = "The manifest holds the namespace, the secrets, the fetch script, the volume, GreyCat, its NetworkPolicy, then its Service: the NodePort opens once the policy holds."
  }
  assert {
    condition     = alltrue([for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.kind == "Namespace" || i.metadata.namespace == "greycat"])
    error_message = "Every object lies in the namespace greycat."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.accessModes == ["ReadWriteOnce"] && !contains(keys(i.spec), "storageClassName") && i.spec.resources.requests.storage == "20Gi" if i.kind == "PersistentVolumeClaim"] == [true]
    error_message = "One ReadWriteOnce volume of 20Gi, on the default storage class: no storageClassName key, since a null would make kubectl apply clear the class the cluster set."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.replicas if i.kind == "StatefulSet"][0] == 1
    error_message = "GreyCat runs in one pod."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.enableServiceLinks if i.kind == "StatefulSet"][0] == false
    error_message = "No service links in the GreyCat pod: GREYCAT_PORT and the like would stop the launcher."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.podManagementPolicy if i.kind == "StatefulSet"][0] == "Parallel"
    error_message = "An update replaces a pod that never became ready: OrderedReady would wait for it forever."
  }
  assert {
    condition = { for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.initContainers[0].env if i.kind == "StatefulSet"][0] : e.name => e.value } == {
      CODE_REPOSITORY = "https://git.example.test/greycat-clever-cloud.git"
      CODE_COMMIT     = "0123456789abcdef0123456789abcdef01234567"
      PROGRAM_FOLDER  = "examples/hello"
    }
    error_message = "The init container fetches the checked commit of this repository, and the program in its folder."
  }
  assert {
    condition     = [for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].env if i.kind == "StatefulSet"][0] : e.value if e.name == "PROGRAM_ACCOUNTS"][0] == "reader:reader:GC_READER_PASSWORD sensor:sensor:GC_SENSOR_PASSWORD"
    error_message = "deploy/launcher/project.sh receives each account of the program as account:role:setting."
  }
  assert {
    condition     = length([for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].env if i.kind == "StatefulSet"][0] : e if endswith(e.name, "_PASSWORD") || startswith(e.name, "CODE_")]) == 0
    error_message = "No password and no read token in the environment of the GreyCat container: the passwords come from the Secret greycat-accounts."
  }
  assert {
    condition     = [for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].env if i.kind == "StatefulSet"][0] : e.value if e.name == "GC_STORE_DIR"] == ["/data/store"]
    error_message = "The launcher keeps the store, its lock, its logs and the archives on the volume."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.volumes[0] if i.kind == "StatefulSet"][0] == { name = "data", persistentVolumeClaim = { claimName = "greycat-store" } }
    error_message = "The volume greycat-store holds the data of GreyCat."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].envFrom if i.kind == "StatefulSet"][0] == [{ secretRef = { name = "greycat-accounts" } }, { secretRef = { name = "greycat-restore", optional = true } }]
    error_message = "The passwords come from the Secret greycat-accounts; the Secret greycat-restore, made by hand for a restore, is optional."
  }
  assert {
    condition     = alltrue([for k, v in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.data if i.metadata.name == "greycat-accounts"][0] : length(base64decode(v)) >= 32]) && length([for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.data if i.metadata.name == "greycat-accounts"][0]) == 3
    error_message = "The admin account and every account of the program have a password of 32 characters or more."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.data if i.metadata.name == "greycat-read-tokens"][0] == {}
    error_message = "A public repository needs no read token."
  }
  assert {
    condition     = alltrue([for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : !contains(keys(i), "stringData")])
    error_message = "Secrets are written with data: kubectl apply never removes a key dropped from stringData, such as the password of a removed account."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.automountServiceAccountToken if i.kind == "StatefulSet"] == [false]
    error_message = "GreyCat gets no token of the cluster."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.data["fetch.sh"] if i.kind == "ConfigMap"] == [file("${path.module}/k8s/fetch.sh")]
    error_message = "The ConfigMap greycat-fetch holds the fetch script of the init container, as it is."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : [for c in i.spec.template.spec.containers : endswith(trimspace(c.args[0]), "./scripts/build.sh\nexec ./scripts/run.sh") if c.name == "greycat"] if i.kind == "StatefulSet"] == [[true]]
    error_message = "The GreyCat container builds the program, then hands over to the launcher."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : [for c in i.spec.template.spec.initContainers : [strcontains(c.args[0], "exec bash /fetch/fetch.sh"), c.volumeMounts[1]] if c.name == "fetch"] if i.kind == "StatefulSet"] == [[[true, { name = "fetch", mountPath = "/fetch", readOnly = true }]]]
    error_message = "The init container runs the fetch script of the ConfigMap greycat-fetch, mounted on /fetch."
  }
  assert {
    condition     = alltrue(flatten([for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : [for c in concat(try(i.spec.template.spec.initContainers, []), i.spec.template.spec.containers) : strcontains(c.args[0], "--no-install-recommends") && length(regexall("apt-get install [^\n]* \\|\\| exit\n", c.args[0])) == 1] if i.kind == "StatefulSet"]))
    error_message = "Every container stops when its packages cannot be installed: set -e alone lets a failed apt-get update through the &&."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].readinessProbe.httpGet.path if i.kind == "StatefulSet"][0] == "/ready"
    error_message = "GreyCat is ready once GET /ready answers, once every account is set up."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : contains(keys(i.spec.template.spec), "affinity") if i.kind == "StatefulSet"] == [false]
    error_message = "On an ALL_IN_ONE cluster, GreyCat runs on the machines of the control plane."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec if i.kind == "Service"] == [{ type = "NodePort", externalTrafficPolicy = "Local", selector = { app = "greycat" }, ports = [{ name = "http", port = 8080, targetPort = 8080, nodePort = 30880 }] }]
    error_message = "The Service greycat publishes port 8080 of GreyCat on port 30880 of the nodes, and keeps the address of each caller (Local) for the NetworkPolicy."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec if i.kind == "NetworkPolicy"] == [{ podSelector = { matchLabels = { app = "greycat" } }, policyTypes = ["Ingress"], ingress = [{ from = [{ ipBlock = { cidr = "10.105.0.0/16" } }], ports = [{ protocol = "TCP", port = 8080 }] }] }]
    error_message = "Port 8080 of GreyCat takes connections from the range of addresses of the Network Group of the cluster only."
  }
  assert {
    condition     = data.external.network_group[0].query.cluster == "kubernetes_01TESTCLUSTER0000000000000000" && data.external.network_group[0].query.organisation == "orga_00000000-0000-0000-0000-000000000001" && data.external.network_group[0].query.kubeconfig == "apiVersion: v1\nkind: Config\n" && data.external.network_group[0].program[2] == "network-group"
    error_message = "The Network Group is the one of the cluster of the module, read from the API."
  }
  assert {
    condition     = output.network_group == "ng_00000000-0000-0000-0000-000000000008" && output.greycat_private_url == "http://kubernetes-apiserver_01TESTCLUSTER0000000000000000.m.ng_00000000-0000-0000-0000-000000000008.cc-ng.cloud:30880"
    error_message = "Members of the Network Group of the cluster reach GreyCat on node_port, at the domain name of the member of the nodes."
  }
  assert {
    condition     = length(data.external.signed_tag) == 0 && data.external.code_commit.query.module == path.module
    error_message = "Without code.version, no tag is checked; the commit of the module folder is."
  }
  assert {
    condition     = terraform_data.data_guard.input == "false" && terraform_data.data_guard_early.input == "false" && terraform_data.data_guard_early.triggers_replace == terraform_data.data_guard.triggers_replace
    error_message = "The volume is kept on destroy by default."
  }
  assert {
    condition     = output.greycat_url == null && output.port_forward_command == "kubectl --kubeconfig kubeconfig -n greycat port-forward svc/greycat 18080:8080"
    error_message = "No public access: kubectl port-forward from the machine of the operator."
  }
  assert {
    condition     = output.code == { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567" }
    error_message = "The code output names the repository and the checked commit."
  }
}

run "no_secret_in_the_input_of_a_step" {
  command = plan

  # OpenTofu copies input to output and shows output in clear: the input of the steps holds no password, read token,
  # kubeconfig or Clever Cloud credential (tests/test_values_in_plans.py runs them).
  assert {
    condition     = terraform_data.objects.input == null && terraform_data.namespace_deletion.input == { script = "${path.module}/scripts/cke.py", namespace = "greycat", force_destroy = "false" } && terraform_data.gateway_removal.input == { peer = "greycat-gateway", namespace = "greycat" }
    error_message = "No secret in the input of objects, namespace_deletion or gateway_removal."
  }
}

run "existing_cluster" {
  command = plan

  variables {
    cluster = { id = "kubernetes_01EXISTING00000000000000000000", kubeconfig = "apiVersion: v1\nkind: Config\n# existing\n" }
  }

  assert {
    condition     = length(clevercloud_kubernetes.this) == 0 && output.cluster_id == "kubernetes_01EXISTING00000000000000000000"
    error_message = "With cluster.id, the module creates no cluster."
  }
  assert {
    condition     = terraform_data.namespace_deletion.triggers_replace.kubeconfig == "apiVersion: v1\nkind: Config\n# existing\n" && terraform_data.namespace_deletion.triggers_replace.key == ["kubernetes_01EXISTING00000000000000000000", "greycat"] && terraform_data.data_guard.triggers_replace[0] == "kubernetes_01EXISTING00000000000000000000"
    error_message = "kubectl uses the given kubeconfig; the volume is guarded against a change of cluster."
  }
  assert {
    condition     = data.external.network_group[0].query.cluster == "kubernetes_01EXISTING00000000000000000000" && data.external.network_group[0].query.kubeconfig == "apiVersion: v1\nkind: Config\n# existing\n"
    error_message = "With cluster.id, the module reads the Network Group of that cluster."
  }
}

run "cluster_id_without_kubeconfig_refused" {
  command = plan

  variables {
    cluster = { id = "kubernetes_01EXISTING00000000000000000000" }
  }

  expect_failures = [var.cluster]
}

run "node_group" {
  command = plan

  variables {
    cluster_topology = { type = "DEDICATED_COMPUTE", flavor = "S" }
    node_group       = { flavor = "XL", size = 2 }
    node_port        = null
  }

  assert {
    condition     = clevercloud_kubernetes_nodegroup.this[0].name == "greycat-nodes" && clevercloud_kubernetes_nodegroup.this[0].flavor == "XL" && clevercloud_kubernetes_nodegroup.this[0].size == 2
    error_message = "The node group <name>-nodes has the given flavor and size."
  }
  assert {
    condition     = clevercloud_kubernetes_nodegroup.this[0].kubernetes_id == clevercloud_kubernetes.this[0].id
    error_message = "The node group belongs to the cluster of the module."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0].matchExpressions[0].key if i.kind == "StatefulSet"] == ["node-role.kubernetes.io/control-plane"]
    error_message = "With a node group, GreyCat avoids the control plane."
  }
}

run "dedicated_compute_without_node_group_refused" {
  command = plan

  variables {
    cluster_topology = { type = "DEDICATED_COMPUTE", flavor = "S" }
  }

  expect_failures = [clevercloud_kubernetes.this]
}

run "node_port" {
  command = plan

  variables {
    node_port = 32767
  }

  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.ports[0].nodePort if i.kind == "Service"] == [32767] && endswith(output.greycat_private_url, ".cc-ng.cloud:32767")
    error_message = "node_port is the port of the Service on the nodes, and of greycat_private_url."
  }
}

run "no_node_port" {
  command = plan

  variables {
    node_port = null
  }

  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec if i.kind == "Service"] == [{ selector = { app = "greycat" }, ports = [{ name = "http", port = 8080, targetPort = 8080 }] }]
    error_message = "Without node_port, the Service greycat is a ClusterIP Service, for kubectl port-forward."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.ingress if i.kind == "NetworkPolicy"] == [[]]
    error_message = "Without node_port, the NetworkPolicy lets nothing in through the network."
  }
  assert {
    condition     = length(data.external.network_group) == 0 && output.network_group == null && output.greycat_private_url == null
    error_message = "Without node_port, the module reads no Network Group and gives no private address."
  }
  assert {
    condition     = output.port_forward_command == "kubectl --kubeconfig kubeconfig -n greycat port-forward svc/greycat 18080:8080"
    error_message = "Without node_port, GreyCat is reached through kubectl port-forward."
  }
}

run "node_port_with_a_node_group_refused" {
  command = plan

  variables {
    cluster_topology = { type = "DEDICATED_COMPUTE", flavor = "S" }
    node_group       = { flavor = "XL", size = 1 }
  }

  expect_failures = [terraform_data.objects]
}

run "node_port_with_a_replicated_control_plane_refused" {
  command = plan

  variables {
    cluster_topology = { type = "ALL_IN_ONE", flavor = "XL", replication_factor = 3 }
  }

  expect_failures = [terraform_data.objects]
}

run "replicated_control_plane_without_node_port" {
  command = plan

  variables {
    cluster_topology = { type = "ALL_IN_ONE", flavor = "XL", replication_factor = 3 }
    node_port        = null
  }

  assert {
    condition     = clevercloud_kubernetes.this[0].topology.replication_factor == 3 && output.greycat_private_url == null
    error_message = "Without node_port, a cluster of several nodes stays allowed."
  }
}

run "node_port_below_the_range_refused" {
  command = plan

  variables {
    node_port = 29999
  }

  expect_failures = [var.node_port]
}

run "node_port_above_the_range_refused" {
  command = plan

  variables {
    node_port = 32768
  }

  expect_failures = [var.node_port]
}

run "node_port_not_whole_refused" {
  command = plan

  variables {
    node_port = 30880.5
  }

  expect_failures = [var.node_port]
}

run "cache_above_the_memory_limit_refused" {
  command = plan

  variables {
    greycat_cache        = "8GB"
    greycat_memory_limit = "6Gi"
  }

  expect_failures = [terraform_data.objects]
}

run "memory_request_above_the_limit_refused" {
  command = plan

  variables {
    greycat_memory_request = "8Gi"
    greycat_memory_limit   = "6Gi"
  }

  expect_failures = [terraform_data.objects]
}

run "sizes" {
  command = plan

  variables {
    greycat_cpu            = "6"
    greycat_memory_request = "12Gi"
    greycat_memory_limit   = "14Gi"
    greycat_cache          = "10GB"
    volume_size            = "50Gi"
    storage_class          = "test-block"
  }

  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].resources if i.kind == "StatefulSet"][0] == { requests = { cpu = "6", memory = "12Gi" }, limits = { memory = "14Gi" } }
    error_message = "The pod requests greycat_cpu and greycat_memory_request, under greycat_memory_limit."
  }
  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec if i.kind == "PersistentVolumeClaim"][0].resources.requests.storage == "50Gi" && [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec if i.kind == "PersistentVolumeClaim"][0].storageClassName == "test-block"
    error_message = "The volume has volume_size, on storage_class."
  }
  assert {
    condition     = output.sizing == { cpu = "6", memory_request = "12Gi", memory_limit = "14Gi", cache = "10GB", volume_size = "50Gi" }
    error_message = "The sizing output gives the resources of the pod, its cache and its volume as the manifest has them."
  }
}

run "null_sizes_take_the_defaults" {
  command = plan

  variables {
    greycat_cpu            = null
    greycat_memory_request = null
    greycat_memory_limit   = null
    greycat_cache          = null
    volume_size            = null
  }

  assert {
    condition     = output.sizing == { cpu = "2", memory_request = "4Gi", memory_limit = "6Gi", cache = "1GB", volume_size = "20Gi" }
    error_message = "A null size takes the default of the module, so that a root module can pass its own variables, null by default."
  }
}

run "maintenance" {
  command = plan

  variables {
    greycat_settings = { GC_MAINTENANCE = "restore", GC_RESTORE_URL = "file:///data/store/backups/test.gcbkp" }
  }

  assert {
    condition     = [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : contains(keys(i.spec.template.spec.containers[0]), "readinessProbe") if i.kind == "StatefulSet"][0] == false
    error_message = "A maintenance start never answers /ready: the probe is left out."
  }
  assert {
    condition     = contains([for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].env if i.kind == "StatefulSet"][0] : "${e.name}=${e.value}"], "GC_RESTORE_URL=file:///data/store/backups/test.gcbkp")
    error_message = "greycat_settings go to the GreyCat container."
  }
  assert {
    condition     = output.greycat_settings == tomap({ GC_MAINTENANCE = "restore", GC_RESTORE_URL = "file:///data/store/backups/test.gcbkp" })
    error_message = "The greycat_settings output gives the settings that the environment of the container holds, and those only."
  }
}

run "signed_link_refused" {
  command = plan

  variables {
    greycat_settings = { GC_RESTORE_URL = "https://cellar.example.test/archive?signature=x" }
  }

  expect_failures = [var.greycat_settings]
}

run "store_dir_refused" {
  command = plan

  variables {
    greycat_settings = { GC_STORE_DIR = "/tmp/store" }
  }

  expect_failures = [var.greycat_settings]
}

run "program_from_its_own_repository" {
  command = plan

  variables {
    program                = { repository = "https://git.example.test/program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "." }
    program_authentication = "test-account:test-token"
  }

  assert {
    condition     = [for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.initContainers[0].env if i.kind == "StatefulSet"][0] : e.value if e.name == "PROGRAM_COMMIT"] == ["89abcdef0123456789abcdef0123456789abcdef"]
    error_message = "The init container fetches the program at its commit."
  }
  assert {
    condition     = { for k, v in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.data if i.metadata.name == "greycat-read-tokens"][0] : k => base64decode(v) } == { program = "test-account:test-token" }
    error_message = "The read token of the program goes to the Secret of the init container."
  }
  assert {
    condition     = output.program == { repository = "https://git.example.test/program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "." }
    error_message = "The program output names its own repository and commit."
  }
}

run "code_version_without_signers_refused" {
  command = plan

  variables {
    code = {
      repository = "https://git.example.test/greycat-clever-cloud.git"
      commit     = "0123456789abcdef0123456789abcdef01234567"
      version    = "v1.0.0"
    }
  }

  expect_failures = [data.external.signed_tag]
}

run "code_version_checked" {
  command = plan

  variables {
    code = {
      repository     = "https://git.example.test/greycat-clever-cloud.git"
      commit         = "0123456789abcdef0123456789abcdef01234567"
      version        = "v1.0.0"
      authentication = "test-account:test-token"
    }
    signers = "test@example.test namespaces=\"git\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestTestTestTestTestTestTestTestTestTestTest"
  }

  assert {
    condition     = length(data.external.signed_tag) == 1 && data.external.signed_tag[0].query.version == "v1.0.0"
    error_message = "code.version is checked against signers."
  }
  assert {
    condition     = { for k, v in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.data if i.metadata.name == "greycat-read-tokens"][0] : k => base64decode(v) } == { code = "test-account:test-token" }
    error_message = "The read token of this repository goes to the Secret of the init container."
  }
}

run "code_commit_of_another_module_refused" {
  command = plan

  variables {
    code = {
      repository = "https://git.example.test/greycat-clever-cloud.git"
      commit     = "1111111111111111111111111111111111111111"
    }
  }

  expect_failures = [data.external.code_commit]
}

run "code_on_this_machine_refused" {
  command = plan

  variables {
    code = {
      repository = "file:///tmp/greycat-clever-cloud"
      commit     = "0123456789abcdef0123456789abcdef01234567"
    }
  }

  expect_failures = [var.code]
}

run "code_with_credentials_in_its_address_refused" {
  command = plan

  variables {
    code = {
      repository = "https://test-account:test-token@git.example.test/greycat-clever-cloud.git"
      commit     = "0123456789abcdef0123456789abcdef01234567"
    }
  }

  expect_failures = [var.code]
}

run "program_with_credentials_in_its_address_refused" {
  command = plan

  variables {
    program = { repository = "https://test-account@git.example.test/program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "." }
  }

  expect_failures = [var.program]
}

run "start_wait_too_short_refused" {
  command = plan

  variables {
    greycat_start_seconds = 10
  }

  expect_failures = [var.greycat_start_seconds]
}

run "warm_up_account_out_of_accounts_refused" {
  command = plan

  variables {
    launcher = {
      prefixes = ["SENSORS_"]
      warm_up  = { function = "sensors::summary", account = "dashboard", file = "warmup.txt" }
    }
  }

  expect_failures = [terraform_data.objects]
}

run "launcher_declarations" {
  command = plan

  variables {
    launcher = {
      prefixes       = ["SENSORS_"]
      ceilings       = ["SENSORS_MAX"]
      files_on_store = true
      warm_up        = { function = "sensors::summary", account = "reader", file = "warmup.txt" }
    }
    program_settings = { SENSORS_MAX = "10" }
  }

  assert {
    condition = { for e in [for i in [for d in split("\n---\n", local.manifest) : yamldecode(d)] : i.spec.template.spec.containers[0].env if i.kind == "StatefulSet"][0] : e.name => e.value if contains(["PROGRAM_PREFIXES", "PROGRAM_CEILINGS", "PROGRAM_FILES_ON_STORE", "PROGRAM_WARM_UP_ACCOUNT", "PROGRAM_WARM_UP_PASSWORD", "SENSORS_MAX"], e.name) } == {
      PROGRAM_PREFIXES         = "SENSORS_"
      PROGRAM_CEILINGS         = "SENSORS_MAX"
      PROGRAM_FILES_ON_STORE   = "1"
      PROGRAM_WARM_UP_ACCOUNT  = "reader"
      PROGRAM_WARM_UP_PASSWORD = "GC_READER_PASSWORD" # the name of a variable: fake local test value (gitleaks:allow)
      SENSORS_MAX              = "10"
    }
    error_message = "The declarations of the program go to the launcher, as deploy/linux hands them over."
  }
}

run "reserved_prefix_refused" {
  command = plan

  variables {
    program_settings = { KUBERNETES_SERVICE_HOST = "x" }
  }

  expect_failures = [var.program_settings]
}

run "cluster_namespace_refused" {
  command = plan

  variables {
    namespace = "kube-system"
  }

  expect_failures = [var.namespace]
}

run "admin_account_refused" {
  command = plan

  variables {
    accounts = { admin = "reader" }
  }

  expect_failures = [var.accounts]
}

run "force_destroy_data" {
  command = plan

  variables {
    force_destroy_data = true
  }

  assert {
    condition     = terraform_data.data_guard.input == "true" && terraform_data.data_guard_early.input == "true" && terraform_data.namespace_deletion.input.force_destroy == "true"
    error_message = "force_destroy_data lets destroy delete the namespace and the volume."
  }
}

# The example roots switch between deploy/linux and deploy/cke with count: the module has no provider block.
run "usable_with_count" {
  command = plan

  module {
    source = "./tests/count"
  }

  variables {
    target = "cke"
  }

  assert {
    condition     = length(output.cluster_ids) == 1
    error_message = "module \"cke\" { count = 1 } plans."
  }
}

run "left_out_with_count" {
  command = plan

  module {
    source = "./tests/count"
  }

  variables {
    target = "linux"
  }

  assert {
    condition     = length(output.cluster_ids) == 0
    error_message = "module \"cke\" { count = 0 } plans nothing."
  }
}
