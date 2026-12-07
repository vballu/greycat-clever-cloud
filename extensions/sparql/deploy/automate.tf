# The automation application, optional: one Linux instance, no public domain, inside the Network Group. It builds this
# repository at the commit deployed and runs the loading tools (extensions/sparql/tools) against GreyCat with the
# automate account, then stays up without restarting them (clevercloud/automate.sh).

locals {
  automate_environment = var.automate == null ? {} : merge(var.automate.settings, {
    AUTOMATE_TASKS = join(",", var.automate.tasks)
    # The benchmark query file of the caller, in base64: automate.sh writes it to the disk of the application and
    # points BENCHMARK_QUERIES_FILE at it.
    AUTOMATE_BENCHMARK_QUERIES = var.automate.benchmark_queries_file == null ? null : filebase64(var.automate.benchmark_queries_file)

    # Read by the tools.
    TARGET_NAME          = var.name
    TARGET_URL           = var.greycat_private_url
    GC_AUTOMATE_PASSWORD = lookup(var.account_passwords, "automate", null)
    CELLAR_BUCKET        = var.automate.cellar_bucket
  })
}

resource "clevercloud_linux" "automate" {
  count              = local.automate_on ? 1 : 0
  name               = "${var.name}-automate"
  description        = "Automation application of the GreyCat ${var.name}"
  region             = var.region
  smallest_flavor    = var.automate.flavor
  biggest_flavor     = var.automate.flavor
  min_instance_count = 1
  max_instance_count = 1

  vhosts = []

  # The Cellar add-on that holds the sources to load, when there is one: its keys reach the tools as CELLAR_ADDON_*.
  dependencies  = var.automate.cellar_id == null ? [] : [var.automate.cellar_id]
  networkgroups = [{ networkgroup_id = var.network_group, fqdn = "${var.name}-automate.cc-ng.cloud" }]

  # Paths from the root of the repository, where the platform runs the commands; mise.toml there gives Python and uv.
  build_command = "./extensions/sparql/deploy/clevercloud/automate.sh build"
  run_command   = "./extensions/sparql/deploy/clevercloud/automate.sh run"

  environment = { for k, v in local.automate_environment : k => v if v != null }

  deployment {
    repository           = var.code.repository
    authentication_basic = var.code.authentication
    commit               = var.code.commit
  }
}

# One instance of the automation application at a time: a loading job never runs twice.
resource "terraform_data" "automate_single_instance" {
  count            = local.automate_on ? 1 : 0
  triggers_replace = [clevercloud_linux.automate[0].id]

  provisioner "local-exec" {
    command = "python3 \"$SCRIPTS/stack.py\" single-instance"
    environment = {
      SCRIPTS       = local.stack_scripts
      CLEVER_TOKEN  = var.clever_token
      CLEVER_SECRET = var.clever_secret
      ORGANISATION  = var.organisation
      APP_ID        = clevercloud_linux.automate[0].id
    }
  }
}
