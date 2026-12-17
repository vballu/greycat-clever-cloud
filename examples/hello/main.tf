# The sensors program of this folder, on a Clever Cloud Linux application or on Clever Kubernetes Engine.

locals {
  # What the program declares: its folder, its accounts with their @role, the operator's role, and its one setting,
  # SENSORS_VALUE_MAX, under a prefix that the launcher checks.
  program          = { folder = "examples/hello" }
  accounts         = { sensor = "sensor", reader = "reader" }
  admin_role       = "reader"
  launcher         = { prefixes = ["SENSORS_"], ranges = ["SENSORS_VALUE_MAX:1:1000000000"] }
  program_settings = { SENSORS_VALUE_MAX = "1000" }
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
  program_settings       = local.program_settings
  greycat_settings       = var.greycat_settings
  greycat_cache          = var.greycat_cache
  greycat_cpu            = var.greycat_cpu
  greycat_memory_request = var.greycat_memory_request
  greycat_memory_limit   = var.greycat_memory_limit
  volume_size            = var.volume_size
  cluster                = var.cluster
  cluster_topology       = var.cluster_topology
  node_port              = var.node_port
  force_destroy_data     = var.force_destroy_data
}
