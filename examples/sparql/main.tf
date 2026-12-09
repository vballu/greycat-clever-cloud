# The SPARQL extension on a Clever Cloud Linux application: GreyCat with the SPARQL engine (deploy/linux), plus the
# bridge and the optional automation application (extensions/sparql/deploy).
#
# The benchmark settings cannot come from the outputs of module.sparql: the automation application is part of it,
# and the bridge depends on GreyCat. The address of the bridge and the reader password are read after a first apply
# (docs/reproducing.md).

module "linux" {
  source = "../../deploy/linux"

  organisation                 = var.organisation
  clever_token                 = var.clever_token
  clever_secret                = var.clever_secret
  region                       = var.region
  name                         = var.name
  network_group                = var.network_group
  public_domain                = var.public_domain
  code                         = var.code
  signers                      = var.signers
  program                      = { folder = module.sparql.program.folder }
  accounts                     = module.sparql.program.accounts
  admin_role                   = module.sparql.program.admin_role
  start_check                  = module.sparql.program.start_check
  launcher                     = module.sparql.program.launcher
  program_settings             = module.sparql.program.program_settings
  greycat_flavor               = var.greycat_flavor
  greycat_build_flavor         = var.greycat_build_flavor
  greycat_cache                = var.greycat_cache
  greycat_settings             = var.greycat_settings
  backup                       = var.backup
  backup_repository_key_id     = var.backup_repository_key_id
  backup_repository_key_secret = var.backup_repository_key_secret
  backup_repository_password   = var.backup_repository_password
  restic_release               = var.restic_release
  force_destroy_data           = var.force_destroy_data
}

module "sparql" {
  source = "../../extensions/sparql/deploy"

  organisation        = var.organisation
  clever_token        = var.clever_token
  clever_secret       = var.clever_secret
  region              = var.region
  name                = var.name
  code                = merge(module.linux.code, { authentication = var.code.authentication })
  greycat_private_url = module.linux.greycat_private_url
  network_group       = module.linux.network_group
  account_passwords   = module.linux.account_passwords
  bridge_domain       = var.bridge_domain
  bridge_flavor       = var.bridge_flavor
  bridge_build_flavor = var.bridge_build_flavor
  bridge_settings     = local.bridge_settings
  reader_username     = var.reader_username
  writer_username     = var.writer_username
  editor              = var.editor
  program_settings    = var.triplestore_settings
  automate = var.automate == null ? null : merge(var.automate, {
    settings               = merge(var.automate.settings, local.benchmark_settings)
    benchmark_queries_file = try(var.benchmark.queries_file, null)
  })
}

# benchmark.bridge_url is read after a first apply: it must be the private address of the bridge.
resource "terraform_data" "benchmark_target" {
  count = var.benchmark == null ? 0 : 1
  input = var.benchmark.bridge_url

  lifecycle {
    precondition {
      condition     = var.benchmark.bridge_url == module.sparql.bridge_private_url
      error_message = "benchmark.bridge_url is not the private address of the bridge: set it to the value of tofu output -raw bridge_private_url."
    }
  }
}

locals {
  # The default graph of the bridge is the union of the named graphs: the tutorials load each dataset into a named
  # graph, and the benchmark queries name no graph. bridge_settings adds further settings of the bridge.
  bridge_settings = merge(var.bridge_settings, { BRIDGE_UNION_DEFAULT_GRAPH = "1" })

  # Both architectures of the bridge, benchmarked over the Network Group with the reader account.
  benchmark_settings = var.benchmark == null ? tomap({}) : merge(
    {
      BENCHMARK_TARGETS           = "embedded=${var.benchmark.bridge_url}/sparql;native=${var.benchmark.bridge_url}/greycat/sparql"
      BENCHMARK_PRIVATE_SUFFIXES  = ".cc-ng.cloud"
      BENCHMARK_EMBEDDED_USER     = var.reader_username
      BENCHMARK_EMBEDDED_PASSWORD = var.benchmark_password
      BENCHMARK_NATIVE_USER       = var.reader_username
      BENCHMARK_NATIVE_PASSWORD   = var.benchmark_password
    },
    var.benchmark.run == null ? {} : { RESULTS_SUBFOLDER = var.benchmark.run },
    var.benchmark.long ? { BENCHMARK_LONG_QUERY = "1" } : {},
  )
}
