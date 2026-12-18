# An Oxigraph SPARQL server on a Linux application, with its store on an FS Bucket, behind a password gate (README.md).
# Everything deployed comes from this repository at one commit, code.commit.

locals {
  suffix = random_id.suffix.hex
  domain = var.public_access ? coalesce(var.oxigraph_domain, "${var.name}-${local.suffix}.cleverapps.io") : null

  # code is sensitive as a whole for its authentication; its other fields are not secrets.
  code = {
    repository = nonsensitive(var.code.repository)
    commit     = nonsensitive(var.code.commit)
    version    = nonsensitive(var.code.version)
  }
  code_authentication = var.code.authentication

  # stack.py is the one of deploy/linux: every module of this repository checks the code the same way.
  stack = "${path.module}/../../../deploy/linux/scripts/stack.py"

  # This module folder, from the root of the repository. The application has no APP_FOLDER: the platform runs
  # CC_PRE_RUN_HOOK from the root of the repository even with one, so every command is a path from that root, as in
  # deploy/linux, and each script moves to its own folder first.
  folder = "examples/sparql/compare-oxigraph"

  # CC_FS_BUCKET is a path from the root of the application, the root of the repository: the FS Bucket is mounted on
  # data/ of this folder, where run.sh and backup.sh check the mount and keep the store (data/store).
  mount = "/${local.folder}/data"

  # The port of the platform, on which it reaches the gate, and the members of the Network Group too. The scripts
  # declare it once too, as PLATFORM_PORT in clevercloud/common.sh.
  platform_port = 8080

  network_group_id = var.network_group == null ? null : (
    try(var.network_group.id, null) == null ? module.network_group[0].id : var.network_group.id
  )
  networkgroup_app = local.network_group_id == null ? null : [{ networkgroup_id = local.network_group_id, fqdn = "${var.name}.cc-ng.cloud" }]

  # Inside the Network Group, members reach the platform name of the application, app-<ID>.m.ng-<group ID>.cc-ng.cloud
  # (IDs without their app_ and ng_ prefixes). The member name given at creation does not resolve inside the group.
  private_url = local.network_group_id == null ? null : "http://app-${trimprefix(clevercloud_linux.oxigraph.id, "app_")}.m.ng-${trimprefix(local.network_group_id, "ng_")}.cc-ng.cloud:${local.platform_port}"

  load_environment = var.load == null ? {} : {
    OXIGRAPH_LOADS               = jsonencode([for s in var.load.sources : { graph = s.graph, source = s.source }])
    OXIGRAPH_LOAD_BUCKET         = try(var.cellar.bucket, "") # without cellar, the precondition below refuses the plan
    OXIGRAPH_OPTIMIZE_AFTER_LOAD = var.load.optimize ? "1" : "0"
    OXIGRAPH_LOAD_STEP_SECONDS   = tostring(var.load.step_hours * 3600)
  }

  # The backup goes to the bucket of cellar, in restic/<name>, unless backup.repository names an S3 bucket of the
  # installation. The host of a Cellar add-on given by ID reaches the application only, through the link
  # (CELLAR_ADDON_HOST): backup.py builds the repository address from it, and the module cannot output it.
  backup_repository = try(var.backup.repository, null)
  restic_password   = var.backup == null ? null : coalesce(var.backup_repository_password, random_password.restic[0].result)
  restic_repository = (
    local.backup_repository == null ? null :
    # Without a prefix, the folder named after the installation: two installations on one bucket never share a
    # repository by chance, where each would prune the snapshots of the other.
    "s3:${local.backup_repository.endpoint}/${local.backup_repository.bucket}/${coalesce(local.backup_repository.prefix, var.name)}"
  )

  backup_environment = var.backup == null ? { OXIGRAPH_BACKUP_INTERVAL_HOURS = "0" } : merge(
    {
      OXIGRAPH_BACKUP_INTERVAL_HOURS       = tostring(var.backup.interval_hours)
      OXIGRAPH_BACKUP_MAX_AGE_HOURS        = tostring(var.backup.max_age_hours)
      OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS = tostring(var.backup.check_interval_hours)
      OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS   = tostring(var.backup.send_timeout_hours)
      OXIGRAPH_BACKUP_KEEP_DAILY           = tostring(var.backup.keep_daily)
      OXIGRAPH_BACKUP_KEEP_WEEKLY          = tostring(var.backup.keep_weekly)
      OXIGRAPH_BACKUP_KEEP_MONTHLY         = tostring(var.backup.keep_monthly)
      OXIGRAPH_BACKUP_COMPRESSION          = var.backup.compression
      OXIGRAPH_BACKUP_HOST                 = var.name
      RESTIC_PASSWORD                      = local.restic_password
    },
    # cellar: the bucket of the linked Cellar add-on, whose keys reach the application as CELLAR_ADDON_KEY_ID and
    # CELLAR_ADDON_KEY_SECRET. s3: the bucket of backup.repository, with the keys of the module variables.
    local.backup_repository == null ? {
      OXIGRAPH_BACKUP_DESTINATION = "cellar"
      OXIGRAPH_BACKUP_BUCKET      = try(var.cellar.bucket, "") # without cellar, the precondition below refuses the plan
      OXIGRAPH_BACKUP_PREFIX      = "restic/${var.name}"
      } : {
      OXIGRAPH_BACKUP_DESTINATION   = "s3"
      RESTIC_REPOSITORY             = local.restic_repository
      OXIGRAPH_BACKUP_S3_KEY_ID     = var.backup_repository_key_id
      OXIGRAPH_BACKUP_S3_KEY_SECRET = var.backup_repository_key_secret
    },
    try(local.backup_repository.region, null) == null ? {} : { OXIGRAPH_BACKUP_S3_REGION = local.backup_repository.region },
  )

  environment = merge(local.load_environment, local.backup_environment, {
    OXIGRAPH_VERSION = var.oxigraph_release.version
    OXIGRAPH_SHA256  = var.oxigraph_release.sha256
    RESTIC_VERSION   = var.restic_release.version
    RESTIC_SHA256    = var.restic_release.sha256

    CC_FS_BUCKET           = "${local.mount}:${clevercloud_fsbucket.oxigraph.host}"
    OXIGRAPH_START_SECONDS = tostring(var.start_seconds)

    OXIGRAPH_USER     = var.username
    OXIGRAPH_PASSWORD = random_password.gate.result

    OXIGRAPH_WRITABLE            = var.writable ? "1" : "0"
    OXIGRAPH_UNION_DEFAULT_GRAPH = var.union_default_graph ? "1" : "0"
    OXIGRAPH_QUERY_PAGE          = var.query_page ? "1" : "0"

    # The scheduled job of the repository, deploy/linux/clevercloud/cron.sh, runs the backup of this application
    # (clevercloud/backup.sh) for this role.
    SCENARIO_ROLE = "oxigraph"
  })
}

resource "random_id" "suffix" {
  byte_length = 3
}

# The module source and code.repository name this repository twice: the code that OpenTofu runs, and the code that
# Clever Cloud deploys. The commit of the checkout that holds the module must be code.commit, and a branch or a tag of
# code.repository must point to it. Anything else stops the plan.
data "external" "source_commit" {
  program = ["python3", local.stack, "source-commit"]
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
  program = ["python3", local.stack, "signed-tag"]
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

# --- Secrets, generated once and kept in the encrypted state ---------------------------------------------------------

resource "random_password" "gate" {
  length  = 32
  special = false
}

# Key of the restic repository, unless backup_repository_password gives the key of an existing one. Lost, the backups
# cannot be read: read it with tofu output -raw restic_password and keep it outside the platform too.
# It is generated even when backup_repository_password is given, and then left unused: generated only without it, it
# would change, and lock the repository out, on the day that backup_repository_password is removed.
resource "random_password" "restic" {
  count   = var.backup == null ? 0 : 1
  length  = 48
  special = false
}

# --- Private network ------------------------------------------------------------------------------------------------

# A Network Group of this installation alone, unless network_group names an existing one, or is null. The module is
# the one of deploy/linux; its description is set at creation only: its main.tf says why.
module "network_group" {
  source      = "../../../deploy/linux/modules/network-group"
  count       = var.network_group != null && try(var.network_group.id, null) == null ? 1 : 0
  name        = "${var.name}-network"
  description = "Private network of Oxigraph"
}

# --- Storage --------------------------------------------------------------------------------------------------------

resource "clevercloud_fsbucket" "oxigraph" {
  name   = "${var.name}-data"
  region = var.region
}

# Two guards: destroy, or a replacement of the FS Bucket, stops unless force_destroy_data was true at the last apply.
#
# data_guard holds the FS Bucket, the generated passwords and the Network Group, and the emptying of the Cellar bucket.
# It depends on all of them, and the application depends on it: it exists before Oxigraph can write to the store,
# even when the first apply stops halfway. On destroy it comes after the application and before all of them: when it
# refuses, the store, the backup password and the Network Group are kept, and the Cellar bucket is not emptied.
resource "terraform_data" "data_guard" {
  triggers_replace = [clevercloud_fsbucket.oxigraph.id]
  input            = tostring(var.force_destroy_data)

  depends_on = [
    module.network_group,
    random_password.gate,
    random_password.restic,
    terraform_data.cellar_bucket_emptying,
  ]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'Oxigraph store kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}

# application_guard depends on the application, so destroy deletes it first: when it refuses, nothing at all is
# deleted, and the store stays served. It is created once the application exists; before that, data_guard alone holds.
resource "terraform_data" "application_guard" {
  input = tostring(var.force_destroy_data)

  depends_on = [clevercloud_linux.oxigraph]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'Oxigraph application and store kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}

# On destroy, with cellar_keys and force_destroy_data, empties the Cellar bucket, every version included: Cellar refuses
# to delete a bucket that holds data. It runs after the application is deleted, so that no backup is written while the
# bucket is emptied, and after data_guard has let destroy through.
#
# No secret goes in input: OpenTofu copies input to output, which it never marks sensitive, so that a plan that
# replaces, removes or changes the resource would show it. The destroy step reads its own values only (self): the key
# secret waits there in triggers_replace, which OpenTofu keeps marked sensitive. A new secret alone changes nothing
# (ignore_changes); after a new key, the step is dropped from the state, then applied again (docs/operations.md), never
# replaced: its replacement runs the emptying.
resource "terraform_data" "cellar_bucket_emptying" {
  count            = var.cellar_keys == null ? 0 : 1
  triggers_replace = { key_secret = sensitive(var.cellar_keys.key_secret) }
  input = {
    host          = var.cellar_keys.host
    key_id        = var.cellar_keys.key_id
    bucket        = var.cellar.bucket
    force_destroy = tostring(var.force_destroy_data)
    stack         = local.stack
  }

  lifecycle {
    ignore_changes = [triggers_replace.key_secret]
  }

  provisioner "local-exec" {
    when    = destroy
    command = "python3 \"$STACK\" empty-bucket"
    environment = {
      STACK             = self.input.stack
      CELLAR_HOST       = self.input.host
      CELLAR_KEY_ID     = self.input.key_id
      CELLAR_KEY_SECRET = self.triggers_replace.key_secret
      BUCKET            = self.input.bucket
      FORCE_DESTROY     = self.input.force_destroy
    }
  }
}

# A state may hold cellar_emptying, the same step with the key secret in input: forgotten, never destroyed, so that its
# emptying never runs. docs/operations.md tells how to drop it from the state before the apply, so that no plan shows
# it.
removed {
  from = terraform_data.cellar_emptying

  lifecycle {
    destroy = false
  }
}

# --- Application ----------------------------------------------------------------------------------------------------

resource "clevercloud_linux" "oxigraph" {
  name               = var.name
  description        = "Oxigraph SPARQL server"
  region             = var.region
  smallest_flavor    = var.oxigraph_flavor
  biggest_flavor     = var.oxigraph_flavor
  min_instance_count = 1
  max_instance_count = 1
  redirect_https     = true

  # An empty list removes the default cleverapps.io domain: the application is then reached inside network_group only.
  vhosts = var.public_access ? [{ fqdn = local.domain }] : []

  # Links the FS Bucket, and the Cellar add-on when it is set: its address and keys reach the application as
  # CELLAR_ADDON_HOST, CELLAR_ADDON_KEY_ID and CELLAR_ADDON_KEY_SECRET.
  dependencies = concat([clevercloud_fsbucket.oxigraph.id], var.cellar == null ? [] : [var.cellar.id])

  networkgroups = local.networkgroup_app

  # Paths from the root of the repository, where the platform runs both (local.folder says why).
  run_command = "./${local.folder}/clevercloud/run.sh"
  hooks {
    pre_run = "./${local.folder}/clevercloud/prerun.sh"
  }

  environment = local.environment

  # Created after the guard of the data, deleted before it.
  depends_on = [terraform_data.data_guard]

  # The reviewed commit, never the head of a branch of code.repository: a push to that repository changes nothing
  # until code.commit is changed.
  deployment {
    repository           = local.code.repository
    authentication_basic = local.code_authentication
    commit               = data.external.source_commit.result.commit
  }

  lifecycle {
    precondition {
      condition     = var.load == null || var.cellar != null
      error_message = "load needs cellar: the Cellar add-on and bucket that hold the datasets."
    }
    precondition {
      condition     = var.backup == null || var.cellar != null || local.backup_repository != null
      error_message = "backup needs cellar, or backup.repository: the bucket that holds the restic repository."
    }
  }
}

# Single instance: the old instance stops before the new one starts. Two Oxigraph servers never open the store at once.
# The provider has no setting for this: it goes through the Clever Cloud API.
resource "terraform_data" "single_instance" {
  triggers_replace = [clevercloud_linux.oxigraph.id]

  provisioner "local-exec" {
    command = "python3 \"$STACK\" single-instance"
    environment = {
      STACK         = local.stack
      CLEVER_TOKEN  = var.clever_token
      CLEVER_SECRET = var.clever_secret
      ORGANISATION  = var.organisation
      APP_ID        = clevercloud_linux.oxigraph.id
    }
  }
}
