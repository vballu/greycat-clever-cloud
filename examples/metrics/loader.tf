# The loader application, when loader is set: one Linux instance, no public domain, in the Network Group of GreyCat
# (on cke, the group of the WireGuard gateway, which forwards port 8080 to GreyCat). On cke, the loader joins the
# group after the gateway is synced, as it needs the address of the gateway: main.tf passes it to deploy/cke as a late
# member, and the gateway is synced again once it exists. It deploys this repository at the commit of GreyCat,
# checked by the module (with code.version, its signed tag), and runs a task of loader/ (start.sh) with the automate
# account: prepare, the raw extraction under loader.prefix into one line per series under loader.prepare_prefix; or
# load, the .ndjson.gz objects of the Cellar bucket under loader.prefix, in lots of loader.files_per_lot.

locals {
  # What the loader reads of the module, output by output: a reference to the whole module (local.greycat) would wait
  # for all of deploy/cke, the second sync of the gateway included, which waits for the loader.
  loader_greycat = var.target == "linux" ? {
    url           = module.linux[0].greycat_private_url
    network_group = module.linux[0].network_group
    passwords     = module.linux[0].account_passwords
    code          = module.linux[0].code
    } : {
    url           = module.cke[0].greycat_private_url
    network_group = module.cke[0].network_group
    passwords     = module.cke[0].account_passwords
    code          = module.cke[0].code
  }

  # The settings of the load task (loader/README.md): its journals go to results/<TARGET_NAME>/ of the bucket.
  loader_environment = var.loader == null ? {} : merge({
    TASK        = var.loader.task
    TARGET_NAME = var.name
    TARGET_URL  = local.loader_greycat.url
    # In the environment of the application, as the module does for GreyCat and the automation application of the
    # triple store: the tool reads it there, never from a command line.
    GC_AUTOMATE_PASSWORD = local.loader_greycat.passwords["automate"]
    CELLAR_BUCKET        = var.loader.cellar_bucket
    SOURCE_PREFIX        = var.loader.prefix
    FILES_PER_LOT        = tostring(var.loader.files_per_lot)
    MAX_STORE_GB         = tostring(var.loader.max_store_gb)
  }, var.loader.task == "prepare" ? { PREPARE_PREFIX = var.loader.prepare_prefix } : {})
}

resource "clevercloud_linux" "loader" {
  count              = var.loader == null ? 0 : 1
  name               = "${var.name}-loader"
  description        = "Loader of the series of a Cellar bucket into the GreyCat ${var.name}"
  region             = var.region
  smallest_flavor    = var.loader.flavor
  biggest_flavor     = var.loader.flavor
  min_instance_count = 1
  max_instance_count = 1

  vhosts = []

  # The Cellar add-on that holds the series: its address and keys reach the loader as CELLAR_ADDON_*.
  dependencies  = [var.loader.cellar_id]
  networkgroups = [{ networkgroup_id = local.loader_greycat.network_group, fqdn = "${var.name}-loader.cc-ng.cloud" }]

  # From the root of the repository, where the platform runs it; mise.toml there gives Python and uv, and start.sh
  # installs the locked packages of the tool (uv run --locked).
  run_command = "./examples/metrics/loader/start.sh"

  environment = local.loader_environment

  deployment {
    repository           = local.loader_greycat.code.repository
    authentication_basic = var.code.authentication
    commit               = local.loader_greycat.code.commit
  }
}

# One instance of the loader at a time, a new deployment included: the old instance stops before the new one starts,
# and no lot is sent by two loaders at once.
resource "terraform_data" "loader_single_instance" {
  count            = var.loader == null ? 0 : 1
  triggers_replace = [clevercloud_linux.loader[0].id]

  provisioner "local-exec" {
    command = "python3 \"$SCRIPTS/stack.py\" single-instance"
    environment = {
      SCRIPTS       = "${path.module}/../../deploy/linux/scripts"
      CLEVER_TOKEN  = var.clever_token
      CLEVER_SECRET = var.clever_secret
      ORGANISATION  = var.organisation
      APP_ID        = clevercloud_linux.loader[0].id
    }
  }
}
