# The SPARQL bridge: one Rust instance behind the Clever Cloud load balancers, over HTTPS. The platform compiles
# extensions/sparql/bridge of this repository at the commit deployed. No script of this repository runs on it.

locals {
  bridge_environment = merge(var.bridge_settings, local.twin_bridge, {
    # The bridge reaches GreyCat inside the Network Group, with the read account, and the write account when writes
    # are on.
    GREYCAT_URL            = var.greycat_private_url
    GREYCAT_USER           = "reader"
    GREYCAT_PASSWORD       = lookup(var.account_passwords, "reader", null)
    GREYCAT_WRITE_USER     = local.writes ? "writer" : null
    GREYCAT_WRITE_PASSWORD = local.writes ? lookup(var.account_passwords, "writer", null) : null

    # Client accounts. Without a writer, the bridge refuses every write.
    SPARQL_USER           = var.reader_username
    SPARQL_PASSWORD       = random_password.sparql_reader.result
    SPARQL_WRITE_USER     = var.writer_username
    SPARQL_WRITE_PASSWORD = local.writes ? random_password.sparql_writer[0].result : null

    BRIDGE_PUBLIC_URL = "${local.bridge_url}/sparql"
    # One load balancer in front of the bridge; the bridge reads the load balancer addresses from
    # CC_REVERSE_PROXY_IPS, which the platform gives to the instance.
    BRIDGE_TRUSTED_PROXIES = "1"
    # The platform reaches the application on the network interface of the instance, not on 127.0.0.1.
    BRIDGE_LISTEN_ADDRESS = "0.0.0.0"

    # The size of the build: a change restarts the bridge, which the provider does not do for build_flavor alone.
    # Nothing reads it.
    SCENARIO_BUILD_FLAVOR = coalesce(var.bridge_build_flavor, var.bridge_flavor)

    # No CC_HEALTH_CHECK_PATH: the platform checks GET /, which answers once the bridge runs. /health also needs
    # GreyCat to answer, and would fail every bridge deployment while GreyCat starts, compacts or restores
    # (extensions/sparql/docs/operations.md, Health check).
  })
}

resource "clevercloud_rust" "bridge" {
  name               = "${var.name}-bridge"
  description        = "SPARQL bridge of the GreyCat ${var.name}"
  region             = var.region
  smallest_flavor    = var.bridge_flavor
  biggest_flavor     = var.bridge_flavor
  build_flavor       = var.bridge_build_flavor
  min_instance_count = 1
  max_instance_count = 1
  redirect_https     = true

  vhosts = [{ fqdn = local.bridge_domain }]

  networkgroups = [{ networkgroup_id = var.network_group, fqdn = "${var.name}-bridge.cc-ng.cloud" }]

  app_folder     = "extensions/sparql/bridge"
  bin            = "oxigraph-bridge"
  rustup_channel = var.bridge_rust_version

  environment = { for k, v in local.bridge_environment : k => v if v != null }

  deployment {
    repository           = var.code.repository
    authentication_basic = var.code.authentication
    commit               = var.code.commit
  }

  lifecycle {
    precondition {
      condition     = alltrue([for a in keys(local.accounts) : contains(nonsensitive(keys(var.account_passwords)), a)])
      error_message = "account_passwords lacks an account of the program output: give deploy/linux the accounts of module.sparql.program, and this module its account_passwords output."
    }
  }
}

# One bridge at a time: its write lock is held by one process (extensions/sparql/docs/operations.md#a-single-bridge).
resource "terraform_data" "bridge_single_instance" {
  triggers_replace = [clevercloud_rust.bridge.id]

  provisioner "local-exec" {
    command = "python3 \"$SCRIPTS/stack.py\" single-instance"
    environment = {
      SCRIPTS       = local.stack_scripts
      CLEVER_TOKEN  = var.clever_token
      CLEVER_SECRET = var.clever_secret
      ORGANISATION  = var.organisation
      APP_ID        = clevercloud_rust.bridge.id
    }
  }
}

locals {
  # stack.py of deploy/linux turns the zero-downtime deployment of an application off: the platform would otherwise run
  # two instances for a while, two write locks for the bridge, a loading job twice for the automation application.
  stack_scripts = "${path.module}/../../../deploy/linux/scripts"
}
