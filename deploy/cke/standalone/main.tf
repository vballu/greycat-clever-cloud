# deploy/cke on its own, in one command: cd deploy/cke/standalone && tofu apply. It creates a CKE cluster with GreyCat
# running examples/hello, the smallest program of this repository; program, accounts, admin_role, launcher and
# program_settings, set together, deploy a program of your own. Every module setting is a variable of this
# configuration: variables.tf starts with the variables of the module, which describe each setting. The module has no
# provider block, so that the example roots can switch it with count; this root gives it its providers (versions.tf).

module "greycat" {
  source = "./.."

  organisation           = var.organisation
  clever_token           = var.clever_token
  clever_secret          = var.clever_secret
  name                   = var.name
  network_group          = var.network_group
  code                   = var.code
  signers                = var.signers
  program                = var.program
  program_authentication = var.program_authentication
  accounts               = var.accounts
  admin_role             = var.admin_role
  start_check            = var.start_check
  launcher               = var.launcher
  greycat_cache          = var.greycat_cache
  greycat_settings       = var.greycat_settings
  program_settings       = var.program_settings
  cluster                = var.cluster
  cluster_version        = var.cluster_version
  cluster_topology       = var.cluster_topology
  node_group             = var.node_group
  namespace              = var.namespace
  greycat_cpu            = var.greycat_cpu
  greycat_memory_request = var.greycat_memory_request
  greycat_memory_limit   = var.greycat_memory_limit
  volume_size            = var.volume_size
  storage_class          = var.storage_class
  greycat_start_seconds  = var.greycat_start_seconds
  late_members           = var.late_members
  gateway                = var.gateway
  base_image             = var.base_image
  force_destroy_data     = var.force_destroy_data
}
