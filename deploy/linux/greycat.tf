# GreyCat: one Linux instance, its store on the FS Bucket, no public domain unless public_domain is set. The
# application deploys this repository at code.commit. Its build assembles the server folder from the program and the
# launcher (deploy/launcher/assemble.sh) and runs the build of the launcher; its start checks the platform, then hands
# over to the launcher (docs/how-it-works.md).

locals {
  account_passwords = { for a, _ in var.accounts : "GC_${upper(a)}_PASSWORD" => random_password.account[a].result }
  warm_up           = var.launcher.warm_up

  greycat_environment = merge(var.program_settings, var.greycat_settings, local.account_passwords, {
    SCENARIO_ROLE = "greycat"
    SCENARIO_NAME = var.name

    # The size of the build. The provider updates build_flavor without deploying, and restarts an application whose
    # environment changes: through this setting, a new build size deploys GreyCat again. Nothing reads it.
    SCENARIO_BUILD_FLAVOR = coalesce(local.greycat_build_flavor, var.greycat_flavor)

    # Mounted at deploy/linux/store of the deployed repository, where the scripts of clevercloud/ work: the path
    # starts at the repository root.
    CC_FS_BUCKET = "/deploy/linux/store:${clevercloud_fsbucket.store.host}"

    # The platform passes a deployment only once GET /ready answers 200, which the launcher writes once every account
    # is set up (deploy/launcher/README.md). A maintenance start
    # (GC_MAINTENANCE) answers 404 there until it ends, and a restore never answers: the setting is left out while
    # greycat_settings sets GC_MAINTENANCE, and comes back with the apply that removes it
    # (docs/operations.md, Health check). An empty GC_MAINTENANCE is a normal start for the launcher, and keeps the
    # check.
    CC_HEALTH_CHECK_PATH = lookup(var.greycat_settings, "GC_MAINTENANCE", "") != "" ? null : "/ready"

    GC_CACHE = var.greycat_cache

    # The account of the operator, for the Explorer. The passwords of the accounts of the program are above.
    GC_ADMIN_PASSWORD = random_password.admin.result

    # What deploy/launcher/project.sh hands over to the launcher, which checks every declaration
    # (deploy/launcher/README.md). Each account as account:role:setting of its password.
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

    # The program, fetched or copied by clevercloud/build.sh.
    PROGRAM_REPOSITORY     = var.program.repository
    PROGRAM_COMMIT         = var.program.commit
    PROGRAM_FOLDER         = var.program.folder
    PROGRAM_AUTHENTICATION = var.program_authentication

    # Scheduled backups: clevercloud/cron.sh makes a full archive when the last one is older than this.
    BACKUP_INTERVAL_HOURS = var.backup == null ? null : tostring(var.backup.interval_hours)
  })
}

resource "clevercloud_linux" "greycat" {
  name               = "${var.name}-greycat"
  description        = "GreyCat, ${var.program.folder}"
  region             = var.region
  smallest_flavor    = var.greycat_flavor
  biggest_flavor     = var.greycat_flavor
  build_flavor       = local.greycat_build_flavor
  min_instance_count = 1
  max_instance_count = 1
  redirect_https     = var.public_domain != null

  # No public domain by default: the provider removes the cleverapps.io domain right after creation, before the first
  # deployment.
  vhosts = var.public_domain == null ? [] : [{ fqdn = var.public_domain }]

  dependencies  = [clevercloud_fsbucket.store.id]
  networkgroups = local.network_group_id == null ? null : [{ networkgroup_id = local.network_group_id, fqdn = "${var.name}-greycat.cc-ng.cloud" }]

  build_command = "./deploy/linux/clevercloud/build.sh"
  run_command   = "./deploy/linux/clevercloud/greycat.sh"

  environment = { for k, v in local.greycat_environment : k => v if v != null }

  # Created after the guard of the store, deleted before it (main.tf).
  depends_on = [terraform_data.data_guard]

  lifecycle {
    precondition {
      condition     = local.warm_up == null || contains(keys(var.accounts), try(local.warm_up.account, ""))
      error_message = "launcher.warm_up.account is an account of accounts: the warm-up logs in with its password."
    }
  }

  deployment {
    repository           = local.code.repository
    authentication_basic = local.code_authentication
    commit               = local.source_commit
  }
}

# Single instance: the old instance stops before the new one starts. The launcher holds a lock on the
# store as well; this setting keeps a deployment from waiting on it. The provider has no setting for this: it goes
# through the Clever Cloud API.
resource "terraform_data" "greycat_single_instance" {
  triggers_replace = [clevercloud_linux.greycat.id]

  provisioner "local-exec" {
    command = "python3 \"$SCRIPTS/stack.py\" single-instance"
    environment = {
      SCRIPTS       = "${path.module}/scripts"
      CLEVER_TOKEN  = var.clever_token
      CLEVER_SECRET = var.clever_secret
      ORGANISATION  = var.organisation
      APP_ID        = clevercloud_linux.greycat.id
    }
  }
}
