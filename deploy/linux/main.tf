# GreyCat alone on Clever Cloud: a GCL program, of this repository or of another one, on a Linux application with an
# FS Bucket, started by the launcher of deploy/launcher. Everything deployed comes from this repository at one
# commit, code.commit. Optional: a private network, a public domain, and scheduled backups (README.md, docs/).

locals {
  suffix = random_id.suffix.hex

  # code is sensitive as a whole for its authentication; its other fields are not secrets.
  code = {
    repository = nonsensitive(var.code.repository)
    commit     = nonsensitive(var.code.commit)
    version    = nonsensitive(var.code.version)
  }
  code_authentication = var.code.authentication

  # code.commit, a commit read before it runs, never the head of a branch. stack.py source-commit finds it to be the
  # commit of the module code that OpenTofu runs: the applications deploy the scripts of the code that planned them,
  # with the launcher and the program of that same commit.
  source_commit = data.external.source_commit.result.commit

  # Build size: greycat_build_flavor, or else the larger of S and greycat_flavor. Below S, an S build instance: the GCL
  # tests of a program soon run out of memory on the 1 GiB of an XS. From S up, the GreyCat instance itself (null).
  greycat_build_flavor = var.greycat_build_flavor != null ? var.greycat_build_flavor : (
    contains(["pico", "nano", "XS"], var.greycat_flavor) ? "S" : null
  )

  network_group_id = var.network_group == null ? null : (
    try(var.network_group.id, null) == null ? module.network_group[0].id : var.network_group.id
  )

  # The port on which the platform reaches an application, fixed by Clever Cloud: GreyCat listens on it.
  platform_port = 8080

  # Where a member of the Network Group reaches GreyCat: the platform name of the application,
  # app-<ID>.m.ng-<group ID>.cc-ng.cloud (IDs without their app_ and ng_ prefixes). The member name given at creation
  # does not resolve inside the group.
  greycat_private_url = local.network_group_id == null ? null : "http://app-${trimprefix(clevercloud_linux.greycat.id, "app_")}.m.ng-${trimprefix(local.network_group_id, "ng_")}.cc-ng.cloud:${local.platform_port}"
}

resource "random_id" "suffix" {
  byte_length = 3
}

# --- The code, checked before anything is deployed --------------------------------------------------------------------

# The module source and code.repository name this repository twice: the code that OpenTofu runs, and the code that
# Clever Cloud deploys to the GreyCat and backup applications. Both are one commit: the commit of the checkout that
# holds the module, which a branch or a tag of code.repository must point to, and which must be code.commit. Anything
# else stops the plan.
data "external" "source_commit" {
  program = ["python3", "${path.module}/scripts/stack.py", "source-commit"]
  query = {
    module         = path.module
    repository     = local.code.repository
    authentication = local.code_authentication == null ? "" : local.code_authentication
  }

  lifecycle {
    postcondition {
      condition     = self.result.commit == local.code.commit
      error_message = "code.commit is not the commit of the module code that OpenTofu runs: pin the module source and code.commit to the same commit."
    }
  }
}

# With code.version: that tag, read from code.repository, must be annotated, signed by a key of signers and point to
# code.commit. Any difference stops the plan: nothing is created or deployed.
data "external" "signed_tag" {
  count   = local.code.version == null ? 0 : 1
  program = ["python3", "${path.module}/scripts/stack.py", "signed-tag"]
  query = {
    repository     = local.code.repository
    version        = local.code.version
    commit         = local.code.commit
    signers        = coalesce(var.signers, "-")
    authentication = local.code_authentication == null ? "" : local.code_authentication
  }

  lifecycle {
    precondition {
      condition     = var.signers != null
      error_message = "code.version needs signers: the keys allowed to sign the tags of this repository."
    }
  }
}

# --- Secrets, generated once for this installation and kept in the encrypted state ----------------------------------
# No variable receives a password: two installations never share one.

resource "random_password" "admin" {
  length  = 48
  special = false
}

resource "random_password" "account" {
  for_each = var.accounts
  length   = 48
  special  = false
}

# --- Private network --------------------------------------------------------------------------------------------------

# A Network Group of this installation alone, unless network_group names an existing one, or is null. Its
# description is set at creation only: modules/network-group/main.tf says why.
module "network_group" {
  source      = "./modules/network-group"
  count       = var.network_group != null && try(var.network_group.id, null) == null ? 1 : 0
  name        = "${var.name}-network"
  description = "Private network of GreyCat"
}

# --- Storage ----------------------------------------------------------------------------------------------------------

resource "clevercloud_fsbucket" "store" {
  name   = "${var.name}-store"
  region = var.region
}

# Two guards keep the data, each refusing destroy unless force_destroy_data was true at the last apply.
#
# data_guard, created first: it depends on the FS Bucket, which holds the store and its archives, on the generated
# secrets and on the Network Group, and every application depends on it. It exists before any application can write
# to the store, even when the first apply stops halfway, and a replacement of the bucket meets it.
resource "terraform_data" "data_guard" {
  triggers_replace = [clevercloud_fsbucket.store.id]
  input            = tostring(var.force_destroy_data)

  depends_on = [
    module.network_group,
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

# applications_guard, created last: it depends on every application, so destroy reaches it first and stops before
# any application, Network Group, add-on or secret is deleted. GreyCat keeps running, at the same address.
resource "terraform_data" "applications_guard" {
  input = tostring(var.force_destroy_data)

  depends_on = [clevercloud_linux.greycat, clevercloud_linux.backup]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'GreyCat and its data kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}
