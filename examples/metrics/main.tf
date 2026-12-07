# The metrics program of this folder, on a Clever Cloud Linux application or on Clever Kubernetes Engine.

locals {
  # What the program declares: its folder, its accounts with their @role, the operator's role, and its one setting,
  # the hours between two scheduled full backups (src/backup.gcl), checked by the launcher, with the start check that
  # says whether main registered the backup. The automate account, for the loader application, only with it.
  program     = { folder = "examples/metrics" }
  accounts    = merge({ loader = "loader" }, var.loader == null ? {} : { automate = "automate" })
  admin_role  = "operator"
  launcher    = { prefixes = ["METRICS_"], ranges = ["METRICS_BACKUP_HOURS:1:8760"] }
  start_check = "backup::backup_registrations"
  # Off (0): no setting at all, which the program reads as off. The launcher's range is 1 to 8760 (its whole numbers
  # start at 1): it refuses "0", and the start stops.
  program_settings = var.backup_hours == 0 ? {} : { METRICS_BACKUP_HOURS = tostring(var.backup_hours) }

  # On cke, the members of the Network Group that this apply creates after the gateway: the gateway is synced again
  # once they exist (deploy/cke, late_members).
  gateway_late_members = var.loader == null ? [] : [clevercloud_linux.loader[0].id]
}

module "linux" {
  count  = var.target == "linux" ? 1 : 0
  source = "../../deploy/linux"

  organisation                 = var.organisation
  clever_token                 = var.clever_token
  clever_secret                = var.clever_secret
  region                       = var.region
  name                         = var.name
  public_domain                = var.public_domain
  code                         = var.code
  signers                      = var.signers
  program                      = local.program
  accounts                     = local.accounts
  admin_role                   = local.admin_role
  launcher                     = local.launcher
  start_check                  = local.start_check
  program_settings             = local.program_settings
  greycat_flavor               = var.greycat_flavor
  greycat_cache                = var.greycat_cache
  greycat_settings             = var.greycat_settings
  backup                       = var.backup
  backup_repository_key_id     = var.backup_repository_key_id
  backup_repository_key_secret = var.backup_repository_key_secret
  backup_repository_password   = var.backup_repository_password
  restic_release               = var.restic_release
  force_destroy_data           = var.force_destroy_data
}

module "cke" {
  count  = var.target == "cke" ? 1 : 0
  source = "../../deploy/cke"

  organisation           = var.organisation
  clever_token           = var.clever_token
  clever_secret          = var.clever_secret
  name                   = var.name
  code                   = var.code
  signers                = var.signers
  program                = local.program
  accounts               = local.accounts
  admin_role             = local.admin_role
  launcher               = local.launcher
  start_check            = local.start_check
  program_settings       = local.program_settings
  greycat_settings       = var.greycat_settings
  late_members           = local.gateway_late_members
  greycat_cache          = var.greycat_cache
  greycat_cpu            = var.greycat_cpu
  greycat_memory_request = var.greycat_memory_request
  greycat_memory_limit   = var.greycat_memory_limit
  volume_size            = var.volume_size
  cluster                = var.cluster
  cluster_topology       = var.cluster_topology
  force_destroy_data     = var.force_destroy_data
}
