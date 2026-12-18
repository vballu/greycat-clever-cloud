# GreyCat alone on Clever Kubernetes Engine: a GCL program of this repository, in one pod of a CKE cluster, its store
# on a Ceph volume, reached from the Network Group of the cluster on a NodePort (README.md).
# The Kubernetes objects are the manifests of k8s/, rendered here and applied by kubectl (scripts/cke.py), never through
# a Kubernetes provider: the cluster does not exist at plan time, and a module with a provider of its own could not
# take count. standalone/ is the root configuration that deploys this module on its own.

locals {
  # The parts of var.code that are not secrets.
  code_repository = nonsensitive(var.code.repository)
  code_version    = nonsensitive(var.code.version)
  # Checked by stack.py source-commit: the pod runs the scripts of the commit of the module code that planned it.
  code_commit = data.external.code_commit.result.commit

  create_cluster = nonsensitive(var.cluster.id == null)
  cluster_id     = local.create_cluster ? clevercloud_kubernetes.this[0].id : nonsensitive(var.cluster.id)
  kubeconfig     = local.create_cluster ? clevercloud_kubernetes.this[0].kubeconfig : var.cluster.kubeconfig

  # The Network Group of the cluster: { id, network, domain } (data.external.network_group), or null without a
  # NodePort.
  network_group = var.node_port == null ? null : data.external.network_group[0].result

  # stack.py is the one of deploy/linux: both modules check the code the same way.
  stack = "${path.module}/../linux/scripts/stack.py"

  # The helper of this module: kubectl and the Network Group API.
  cke = "${path.module}/scripts/cke.py"
}

# --- The code, checked before anything is deployed ------------------------------------------------------------------

# The module source and code.repository name this repository twice: the code that OpenTofu runs, and the code that the
# pod fetches. Both are one commit: the commit of the module folder, which a branch or a tag of code.repository must
# point to, and which must be code.commit. Anything else stops the plan.
data "external" "code_commit" {
  program = ["python3", local.stack, "source-commit"]
  query = {
    module         = path.module
    repository     = var.code.repository
    authentication = var.code.authentication == null ? "" : var.code.authentication
  }

  lifecycle {
    postcondition {
      condition     = self.result.commit == nonsensitive(var.code.commit)
      error_message = "code.commit is not the commit of the module code that OpenTofu runs: pin the module source and code.commit to the same commit."
    }
  }
}

# code.version, when given: an annotated tag, signed by a key of signers, that points to code.commit.
data "external" "signed_tag" {
  count   = local.code_version == null ? 0 : 1
  program = ["python3", local.stack, "signed-tag"]
  query = {
    repository     = var.code.repository
    version        = var.code.version
    commit         = var.code.commit
    signers        = coalesce(var.signers, "-")
    authentication = var.code.authentication == null ? "" : var.code.authentication
  }

  lifecycle {
    precondition {
      condition     = var.signers != null
      error_message = "code.version is checked against signers: give the keys allowed to sign the tags of this repository."
    }
  }
}

# --- Secrets, generated once for this installation and kept in the encrypted state ----------------------------------

resource "random_password" "admin" {
  length  = 48
  special = false
}

resource "random_password" "account" {
  for_each = var.accounts
  length   = 48
  special  = false
}

# --- Cluster ----------------------------------------------------------------------------------------------------------

# persistent_storage installs the CSI driver of the Ceph volumes; the API leaves it off otherwise.
resource "clevercloud_kubernetes" "this" {
  count              = local.create_cluster ? 1 : 0
  name               = "${var.name}-k8s"
  version            = var.cluster_version
  persistent_storage = true
  topology           = var.cluster_topology

  lifecycle {
    precondition {
      condition     = var.cluster_topology.type != "DEDICATED_COMPUTE" || var.node_group != null
      error_message = "A DEDICATED_COMPUTE control plane runs no workload: give a node_group."
    }
  }
}

resource "clevercloud_kubernetes_nodegroup" "this" {
  count         = var.node_group == null ? 0 : 1
  kubernetes_id = local.cluster_id
  name          = "${var.name}-nodes"
  flavor        = var.node_group.flavor
  size          = var.node_group.size
}

# --- Private network --------------------------------------------------------------------------------------------------

# CKE gives each cluster, kubernetes_<ID>, a Network Group of its own, with one member, kubernetes-apiserver_<ID>,
# whose peers are the nodes. An application that joins that group reaches GreyCat on its NodePort (k8s/greycat.yaml),
# at the domain name of that member. The platform keeps the peers of the members of a group in sync when one restarts
# or moves; an external peer, such as a WireGuard gateway pod, keeps the list of peers read when it was configured,
# and loses a member that restarts. The provider does not expose the group of a cluster: scripts/cke.py reads it from
# the API, with its range of addresses (for the NetworkPolicy) and the domain name of the member.
#
# The Service answers on the node that runs GreyCat only (externalTrafficPolicy Local, k8s/greycat.yaml), and the
# domain name of the member points to its peers: a NodePort serves a cluster of one node only. The precondition refuses
# the clusters of more than one node that the module creates (terraform_data.objects, kubernetes.tf). For any cluster,
# the script refuses another topology than ALL_IN_ONE with a replication factor of 1 (the others list their workers
# only in kubectl get nodes), then counts the nodes with kubectl.
data "external" "network_group" {
  count   = var.node_port == null ? 0 : 1
  program = ["python3", local.cke, "network-group"]
  query = {
    clever_token  = var.clever_token
    clever_secret = var.clever_secret
    organisation  = var.organisation
    cluster       = local.cluster_id
    kubeconfig    = local.kubeconfig
  }
}

# --- Data -------------------------------------------------------------------------------------------------------------

# Two guards keep the volume, which holds the store and its archives. Their destroy steps fail unless
# force_destroy_data was true at the last apply, and everything they come before is then kept.
#
# data_guard_early comes right after the namespace and before every other Kubernetes object: even when the first apply
# fails after GreyCat has written to the volume (the wait for its start), destroy stops at it, before the namespace
# and the volume go.
resource "terraform_data" "data_guard_early" {
  triggers_replace = [local.cluster_id, var.namespace]
  input            = tostring(var.force_destroy_data)

  depends_on = [terraform_data.namespace_deletion]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'GreyCat data kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}

# data_guard depends on the cluster, the Kubernetes objects and the secrets: destroy, a change of namespace, or a
# replacement of the cluster stops at it before anything goes.
resource "terraform_data" "data_guard" {
  triggers_replace = [local.cluster_id, var.namespace]
  input            = tostring(var.force_destroy_data)

  depends_on = [
    clevercloud_kubernetes.this,
    clevercloud_kubernetes_nodegroup.this,
    terraform_data.namespace_deletion,
    terraform_data.objects,
    random_password.admin,
    random_password.account,
  ]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'GreyCat data kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}
