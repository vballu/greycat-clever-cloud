# The SPARQL extension around a GreyCat deployed by deploy/linux: the bridge (a Rust application), the optional
# automation application (a Linux application that runs the loading tools), and the program declaration that
# deploy/linux receives (the program output). The declaration is computed from this module's variables and from
# extensions/sparql/server/hooks/project.sh, never from an output of deploy/linux: the caller feeds each module with
# the other's outputs without a cycle.

locals {
  # --- The declaration of the triple store to the launcher ------------------------------------------------------------
  # Read from hooks/project.sh, the one place where it is written: a local run reads that file itself, a deployment
  # gets the same values through deploy/linux. Each declaration there is NAME="value" or NAME=value on its own line.
  declared = {
    for m in regexall("(?m)^(PROJECT_[A-Z_]+)=(?:\"([^\"]*)\"|([^\\s\"]*))$", file("${path.module}/../server/hooks/project.sh")) :
    m[0] => join("", [for g in [m[1], m[2]] : g == null ? "" : g])
  }
  # A list declaration: its words, whatever the spaces and line breaks between them.
  words = { for k, v in local.declared : k => regexall("[^\\s]+", v) }

  prefixes = local.words["PROJECT_PREFIXES"]
  ceilings = local.words["PROJECT_CEILINGS"]
  ranges   = local.words["PROJECT_RANGES"]
  # Every TRIPLESTORE_ setting that the launcher accepts: the ceilings and the ranges.
  engine_settings = concat(local.ceilings, [for r in local.ranges : split(":", r)[0]])

  writes = var.writer_username != null

  # Whether the automation application is on, without the marks of its settings: a sensitive setting (a password
  # for the benchmark, say) would make the comparison sensitive, and with it the accounts of the program output,
  # which deploy/linux reads in a for_each. The answer itself holds no secret. nonsensitive refuses a value that is not
  # sensitive on some releases: try then keeps the plain comparison.
  automate_on = try(nonsensitive(var.automate != null), var.automate != null)
  # The accounts of the triple store, account => role, from project.sh: account:password setting (the role is the
  # account name) or account:role:password setting. The optional ones are kept only when on: the writer when writes
  # are on, automate with the automation application, editor when editor is true.
  declared_accounts = [for a in local.words["PROJECT_ACCOUNTS"] : split(":", a)]
  optional_accounts = { writer = local.writes, automate = local.automate_on, editor = var.editor }
  accounts = {
    for p in local.declared_accounts : p[0] => length(p) == 3 ? p[1] : p[0]
    if lookup(local.optional_accounts, p[0], true)
  }

  # The ceilings that the bridge and GreyCat each read under a name of their own, bridge name => GreyCat name.
  twin_ceilings = {
    BRIDGE_IRI_MAX_BYTES                 = "TRIPLESTORE_IRI_MAX_BYTES"
    BRIDGE_RESPONSE_MAX_MIB              = "TRIPLESTORE_RESPONSE_MAX_MIB"
    BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB = "TRIPLESTORE_QUERY_TEXT_MAX_KIB"
  }
  twin_values = {
    BRIDGE_IRI_MAX_BYTES                 = var.twin_ceilings.iri_max_bytes
    BRIDGE_RESPONSE_MAX_MIB              = var.twin_ceilings.response_max_mib
    BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB = var.twin_ceilings.query_text_max_kib
  }
  twin_bridge  = { for b, v in local.twin_values : b => tostring(v) if v != null }
  twin_greycat = { for b, v in local.twin_values : local.twin_ceilings[b] => tostring(v) if v != null }

  program = {
    folder      = "extensions/sparql/server"
    accounts    = local.accounts
    admin_role  = local.declared["PROJECT_ADMIN_ROLE"]
    start_check = local.declared["PROJECT_START_CHECK"]
    # settings: those under the prefixes; the others of project.sh (GC_BACKUPS_MAX) are set by deploy/linux for every
    # program.
    launcher = {
      prefixes       = local.prefixes
      settings       = [for s in local.words["PROJECT_SETTINGS"] : s if anytrue([for p in local.prefixes : startswith(s, p)])]
      ceilings       = local.ceilings
      ranges         = local.ranges
      build_hook     = local.declared["PROJECT_BUILD_HOOK"]
      files_on_store = local.declared["PROJECT_FILES_ON_STORE"] == "1"
      warm_up = {
        function  = local.declared["PROJECT_WARM_UP_FUNCTION"]
        arguments = local.declared["PROJECT_WARM_UP_ARGUMENTS"]
        account   = local.declared["PROJECT_WARM_UP_ACCOUNT"]
        file      = local.declared["PROJECT_WARM_UP_FILE"]
      }
    }
    program_settings = merge(var.program_settings, local.twin_greycat)
  }

  # --- The applications -----------------------------------------------------------------------------------------------
  # The port on which the platform reaches an application, fixed by Clever Cloud.
  platform_port = 8080
  bridge_domain = coalesce(var.bridge_domain, "${var.name}-${random_id.suffix.hex}.cleverapps.io")
  bridge_url    = "https://${local.bridge_domain}"
  # Where a member of the Network Group reaches the bridge: the platform name of the application,
  # app-<ID>.m.ng-<group ID>.cc-ng.cloud (IDs without their app_ and ng_ prefixes), as deploy/linux does for GreyCat.
  bridge_private_url = "http://app-${trimprefix(clevercloud_rust.bridge.id, "app_")}.m.ng-${trimprefix(var.network_group, "ng_")}.cc-ng.cloud:${local.platform_port}"
  # The BRIDGE_ settings that the module sets: bridge_settings refuses them, instead of losing them without a word.
  bridge_module_settings = ["BRIDGE_PUBLIC_URL", "BRIDGE_TRUSTED_PROXIES", "BRIDGE_LISTEN_ADDRESS"]
}

resource "random_id" "suffix" {
  byte_length = 3
}

# The passwords of the client accounts of the bridge, generated once for this installation and kept in the encrypted
# state. The GreyCat accounts are deploy/linux's.
resource "random_password" "sparql_reader" {
  length  = 48
  special = false
}

resource "random_password" "sparql_writer" {
  count   = local.writes ? 1 : 0
  length  = 48
  special = false
}
