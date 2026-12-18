# The Kubernetes objects of GreyCat: the manifests of k8s/, rendered with the values of the module, then applied by
# kubectl through scripts/cke.py, with the kubeconfig of the cluster in a temporary file of mode 0600.
#
# The GreyCat pod (k8s/greycat.yaml):
#   fetch (init container)  fetches this repository at code.commit, with the read token of the Secret
#                           greycat-read-tokens, which only this container mounts, and assembles server/ with
#                           deploy/launcher/assemble.sh, as deploy/linux does (k8s/fetch.sh);
#   greycat                 runs the build of the launcher (GreyCat installed from archives checked by their SHA-256,
#                           the GCL tests), then the launcher, its store on the volume.
# The Service greycat publishes port 8080 of the pod on node_port of the node, and the NetworkPolicy greycat lets in
# the range of addresses of the Network Group of the cluster only; without node_port, a ClusterIP Service and no
# ingress.

locals {
  account_passwords = { for a, _ in var.accounts : "GC_${upper(a)}_PASSWORD" => random_password.account[a].result }
  warm_up           = var.launcher.warm_up

  # What deploy/launcher/project.sh hands over to the launcher, the same settings as deploy/linux.
  program_declarations = {
    PROGRAM_ACCOUNTS          = length(var.accounts) == 0 ? null : join(" ", [for a, r in var.accounts : "${a}:${r}:GC_${upper(a)}_PASSWORD"])
    PROGRAM_ADMIN_ROLE        = var.admin_role
    PROGRAM_START_CHECK       = var.start_check
    PROGRAM_PREFIXES          = length(var.launcher.prefixes) == 0 ? null : join(" ", var.launcher.prefixes)
    PROGRAM_SETTING_NAMES     = length(var.launcher.settings) == 0 ? null : join(" ", var.launcher.settings)
    PROGRAM_CEILINGS          = length(var.launcher.ceilings) == 0 ? null : join(" ", var.launcher.ceilings)
    PROGRAM_RANGES            = length(var.launcher.ranges) == 0 ? null : join(" ", var.launcher.ranges)
    PROGRAM_BUILD_HOOK        = var.launcher.build_hook
    PROGRAM_CHECKSUMS_FILE    = var.launcher.checksums_file
    PROGRAM_FILES_ON_STORE    = var.launcher.files_on_store ? "1" : null
    PROGRAM_WARM_UP_FUNCTION  = try(local.warm_up.function, null)
    PROGRAM_WARM_UP_ARGUMENTS = try(local.warm_up.arguments, null)
    PROGRAM_WARM_UP_ACCOUNT   = try(local.warm_up.account, null)
    PROGRAM_WARM_UP_PASSWORD  = local.warm_up == null ? null : "GC_${upper(local.warm_up.account)}_PASSWORD"
    PROGRAM_WARM_UP_FILE      = try(local.warm_up.file, null)
  }
  # The resources of the GreyCat container and the size of its volume, in the manifest and in the sizing output.
  greycat_resources = {
    requests = { cpu = var.greycat_cpu, memory = var.greycat_memory_request }
    limits   = { memory = var.greycat_memory_limit }
  }
  volume_size = var.volume_size
  # A maintenance start (GC_MAINTENANCE) never answers /ready: no readiness probe, and no wait for it.
  maintenance = lookup(var.greycat_settings, "GC_MAINTENANCE", "") != ""

  greycat_environment = {
    for k, v in merge(var.program_settings, var.greycat_settings, local.program_declarations, { GC_CACHE = var.greycat_cache }) : k => v if v != null
  }
  fetch_environment = {
    for k, v in {
      CODE_REPOSITORY    = local.code_repository
      CODE_COMMIT        = local.code_commit
      PROGRAM_REPOSITORY = var.program.repository
      PROGRAM_COMMIT     = var.program.commit
      PROGRAM_FOLDER     = var.program.folder
    } : k => v if v != null
  }

  fetch_script   = file("${path.module}/k8s/fetch.sh")
  account_secret = merge(local.account_passwords, { GC_ADMIN_PASSWORD = random_password.admin.result })
  read_tokens    = { for k, v in { code = var.code.authentication, program = var.program_authentication } : k => v if nonsensitive(v != null) }

  # The machines of an ALL_IN_ONE cluster are its control plane: the pods go there. With a node group, they avoid it.
  affinity = var.node_group == null ? null : {
    nodeAffinity = {
      requiredDuringSchedulingIgnoredDuringExecution = {
        nodeSelectorTerms = [{ matchExpressions = [{ key = "node-role.kubernetes.io/control-plane", operator = "DoesNotExist" }] }]
      }
    }
  }
  labels = { "app.kubernetes.io/part-of" = var.name }
  # The templates end it with `|| exit`: set -e does not stop on a failed apt-get update, which && hides.
  apt_install = "timeout 600 apt-get update -q && timeout 600 apt-get install -y -q --no-install-recommends"

  # The documents of the manifest, separated by ---.
  manifest = trimspace(templatefile("${path.module}/k8s/greycat.yaml", {
    namespace           = var.namespace
    labels              = local.labels
    image               = var.base_image
    apt_install         = local.apt_install
    affinity            = local.affinity
    accounts            = { for k, v in local.account_secret : k => base64encode(v) }
    read_tokens         = { for k, v in local.read_tokens : k => base64encode(v) }
    fetch_script        = local.fetch_script
    configuration       = sha256(jsonencode([local.fetch_script, local.account_secret, local.read_tokens]))
    storage_class       = var.storage_class
    volume_size         = local.volume_size
    fetch_environment   = local.fetch_environment
    greycat_environment = local.greycat_environment
    resources           = local.greycat_resources
    readiness           = !local.maintenance
    node_port           = var.node_port
    network             = try(local.network_group.network, null)
  }))

  # Cache and memory limit in bytes: the cache stays under the limit, with room for the workers of GreyCat.
  units         = { KB = 1024, MB = 1048576, GB = 1073741824, TB = 1099511627776, Mi = 1048576, Gi = 1073741824 }
  cache_bytes   = tonumber(regex(local.cache_pattern, var.greycat_cache)[0]) * local.units[regex(local.cache_pattern, var.greycat_cache)[1]]
  limit_bytes   = tonumber(regex(local.memory_pattern, var.greycat_memory_limit)[0]) * local.units[regex(local.memory_pattern, var.greycat_memory_limit)[1]]
  request_bytes = tonumber(regex(local.memory_pattern, var.greycat_memory_request)[0]) * local.units[regex(local.memory_pattern, var.greycat_memory_request)[1]]
}

# Deletes the namespace on destroy, the volume with it, once data_guard has let destroy go on. Replaced only when the
# cluster or the namespace changes, which data_guard guards as well.
#
# No secret goes in input: OpenTofu copies input to output, which it never marks sensitive, so that a plan that
# replaces, removes or changes the resource would show it. The destroy step reads its own values only (self): the
# kubeconfig waits there in triggers_replace, which OpenTofu keeps marked sensitive. A new kubeconfig alone changes
# nothing (ignore_changes): the one kept holds a client certificate of the cluster, which stays valid, and a replacement
# takes the new one. A kubeconfig that no longer works is renewed by dropping this step from the state, then an apply
# (README.md), never by a replacement, which would run the deletion. Like the guards, the step deletes nothing unless
# force_destroy_data was true at the last apply.
resource "terraform_data" "namespace_deletion" {
  triggers_replace = { key = [local.cluster_id, var.namespace], kubeconfig = sensitive(local.kubeconfig) }
  input = {
    script        = local.cke
    namespace     = var.namespace
    force_destroy = tostring(var.force_destroy_data)
  }

  depends_on = [clevercloud_kubernetes_nodegroup.this]

  lifecycle {
    ignore_changes = [triggers_replace.kubeconfig]
  }

  provisioner "local-exec" {
    when    = destroy
    command = "python3 \"$SCRIPT\" delete-namespace"
    environment = {
      SCRIPT             = self.input.script
      KUBECONFIG_CONTENT = self.triggers_replace.kubeconfig
      NAMESPACE          = self.input.namespace
      FORCE_DESTROY      = self.input.force_destroy
    }
  }
}

# Applies the manifest again whenever it changes. No destroy step: the namespace above holds every object. The manifest
# holds the passwords and the read tokens: it reaches the step through its environment, never input (namespace_deletion
# above), and the replacement follows its digest.
resource "terraform_data" "objects" {
  triggers_replace = [local.cluster_id, sha256(local.manifest)]

  # After the early guard: destroy then reaches it before the namespace and its volume (main.tf).
  depends_on = [terraform_data.data_guard_early]

  lifecycle {
    precondition {
      condition     = local.cache_bytes < local.limit_bytes
      error_message = "greycat_cache is not under greycat_memory_limit: GreyCat would be stopped for lack of memory."
    }
    precondition {
      condition     = local.request_bytes <= local.limit_bytes
      error_message = "greycat_memory_request is above greycat_memory_limit."
    }
    precondition {
      condition     = var.node_port == null || (var.node_group == null && var.cluster_topology.replication_factor == 1)
      error_message = "node_port serves a cluster of one node only: no node_group and a cluster_topology.replication_factor of 1, or node_port = null (GreyCat then reached through kubectl port-forward). A cluster of several nodes with a NodePort is not supported."
    }
    precondition {
      condition     = local.warm_up == null || contains(keys(var.accounts), try(local.warm_up.account, ""))
      error_message = "launcher.warm_up.account is an account of accounts: the warm-up logs in with its password."
    }
  }

  provisioner "local-exec" {
    command = "python3 \"$SCRIPT\" apply"
    environment = {
      SCRIPT             = local.cke
      KUBECONFIG_CONTENT = local.kubeconfig
      MANIFEST           = local.manifest
      NAMESPACE          = var.namespace
      VOLUME_SIZE        = local.volume_size
      ROLLOUT_SECONDS    = local.maintenance ? "0" : tostring(var.greycat_start_seconds)
    }
  }
}
