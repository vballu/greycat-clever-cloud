# GreyCat alone on Clever Cloud, from the module of the folder above, in one command: cd deploy/linux/standalone &&
# tofu apply. Every module setting is a variable of this configuration: variables.tf starts with the variables of the
# module, which describe each setting. By default it deploys examples/hello, the smallest program of this repository;
# program, accounts, admin_role, launcher and program_settings, set together, deploy a program of your own.

module "greycat" {
  source = "./.."

  organisation                 = var.organisation
  clever_token                 = var.clever_token
  clever_secret                = var.clever_secret
  region                       = var.region
  name                         = var.name
  network_group                = var.network_group
  public_domain                = var.public_domain
  code                         = var.code
  signers                      = var.signers
  program                      = var.program
  program_authentication       = var.program_authentication
  accounts                     = var.accounts
  admin_role                   = var.admin_role
  start_check                  = var.start_check
  launcher                     = var.launcher
  greycat_flavor               = var.greycat_flavor
  greycat_build_flavor         = var.greycat_build_flavor
  greycat_cache                = var.greycat_cache
  greycat_settings             = var.greycat_settings
  program_settings             = var.program_settings
  backup                       = var.backup
  backup_repository_key_id     = var.backup_repository_key_id
  backup_repository_key_secret = var.backup_repository_key_secret
  backup_repository_password   = var.backup_repository_password
  restic_release               = var.restic_release
  force_destroy_data           = var.force_destroy_data
}
