# --- Patterns ---------------------------------------------------------------------------------------------------------

# Each form that several validations check is written here once, and read by all of them.
locals {
  instance_size_pattern  = "^(pico|nano|XS|S|M|L|XL|[2-9]XL)$" # a Clever Cloud instance size
  client_account_pattern = "^[a-z][a-z0-9_-]{1,31}$"           # a client account of the bridge
  test_setting_pattern   = "_TEST(_|$)"                        # a test setting of the extension
}

# --- Clever Cloud ---------------------------------------------------------------------------------------------------

variable "organisation" {
  description = "ID of the Clever Cloud organisation that holds every resource: the organisation output of deploy/linux."
  type        = string

  validation {
    condition     = can(regex("^(orga|user)_[0-9a-f-]+$", var.organisation))
    error_message = "organisation is an organisation ID: orga_..., or user_... for a personal space."
  }
}

variable "clever_token" {
  description = "OAuth token of the Clever Cloud account (clever login). Local-exec steps sign their Clever Cloud API requests with it, once per application to turn zero-downtime deployment off."
  type        = string
  sensitive   = true
}

variable "clever_secret" {
  description = "OAuth secret paired with clever_token."
  type        = string
  sensitive   = true
}

variable "region" {
  description = "Clever Cloud region of the applications: the region of deploy/linux."
  type        = string
  default     = "par"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,31}$", var.region))
    error_message = "region is a Clever Cloud region code, such as par: lower-case letters, digits and hyphens."
  }
}

variable "name" {
  description = "Prefix of the names of the applications: the name output of deploy/linux."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name))
    error_message = "name is 2 to 21 lower-case letters, digits and hyphens, starting with a letter."
  }
}

# --- What deploy/linux gives --------------------------------------------------------------------------------------------

variable "code" {
  description = "This repository at the commit deployed: the code output of deploy/linux, with the authentication given to it. The bridge and the automation application build from it."
  type = object({
    repository     = string
    commit         = string
    authentication = optional(string)
  })
  sensitive = true

  validation {
    condition     = can(regex("^(file|https)://[^\\s]+$", var.code.repository)) && can(regex("^[0-9a-f]{40}$", var.code.commit))
    error_message = "code is the code output of deploy/linux: a file:// or https:// git address and a full commit hash."
  }
}

variable "greycat_private_url" {
  description = "Address of GreyCat inside the Network Group: the greycat_private_url output of deploy/linux. The bridge and the automation application reach GreyCat there."
  type        = string

  validation {
    condition     = can(regex("^http://[a-z0-9.-]+:[0-9]+$", var.greycat_private_url))
    error_message = "greycat_private_url is the greycat_private_url output of deploy/linux, http://<host>:<port>: GreyCat needs a Network Group (network_group of deploy/linux not null)."
  }
}

variable "network_group" {
  description = "ID of the Network Group of GreyCat: the network_group output of deploy/linux. The bridge and the automation application join it."
  type        = string

  validation {
    condition     = can(regex("^ng_[0-9a-f-]+$", var.network_group))
    error_message = "network_group is the ID of a Network Group, ng_...: deploy/linux needs one (its network_group not null)."
  }
}

variable "account_passwords" {
  description = "Passwords of the GreyCat accounts: the account_passwords output of deploy/linux, fed with the accounts of the program output of this module (reader, and writer, automate and editor when they are on)."
  type        = map(string)
  sensitive   = true
}

# --- What this module hands to deploy/linux -----------------------------------------------------------------------------

variable "editor" {
  description = "An Explorer account editor in GreyCat, role full_admin: every permission of the triple store (read, write, load, maintenance, revoke) and GreyCat's admin and world. It can create, change and remove accounts and reset their passwords (writer's included, which writes without the bridge quota), back up and export the whole store, and give itself a ten-year session. Its password is the editor key of the account_passwords output of deploy/linux. false (default): the account is not set up; one set up earlier stays in GreyCat, with any account it created, until removed with runtime::Identity::remove (extensions/sparql/docs/operations.md, Accounts and sessions). The admin account keeps the read-only viewer role either way."
  type        = bool
  default     = false
  nullable    = false
}

variable "program_settings" {
  description = "Further settings of the GCL engine, TRIPLESTORE_* (extensions/sparql/docs/settings.md), which the program output carries to deploy/linux. A ceiling shared with the bridge is set in twin_ceilings instead."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k, v in var.program_settings : contains(local.engine_settings, k) && can(regex("^[0-9]{1,12}$", v))])
    error_message = "program_settings keys are the TRIPLESTORE_ ceilings and ranges of the engine (hooks/project.sh), with whole numbers as values."
  }
  validation {
    condition     = length(setintersection(keys(var.program_settings), values(local.twin_ceilings))) == 0
    error_message = "TRIPLESTORE_IRI_MAX_BYTES, TRIPLESTORE_RESPONSE_MAX_MIB and TRIPLESTORE_QUERY_TEXT_MAX_KIB are set in twin_ceilings, for GreyCat and the bridge at once."
  }
}

variable "twin_ceilings" {
  description = "The three ceilings that GreyCat and the bridge each read under a name of their own, set once for both, so that one process never accepts what the other refuses. iri_max_bytes: TRIPLESTORE_IRI_MAX_BYTES and BRIDGE_IRI_MAX_BYTES (256 to 16384). response_max_mib: TRIPLESTORE_RESPONSE_MAX_MIB and BRIDGE_RESPONSE_MAX_MIB. query_text_max_kib: TRIPLESTORE_QUERY_TEXT_MAX_KIB and BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB. Null: the default of both."
  type = object({
    iri_max_bytes      = optional(number)
    response_max_mib   = optional(number)
    query_text_max_kib = optional(number)
  })
  default = {}

  validation {
    condition     = alltrue([for v in values(var.twin_ceilings) : v == null || try(floor(v) == v && v >= 0, false)])
    error_message = "twin_ceilings are whole numbers."
  }
  validation {
    condition     = var.twin_ceilings.iri_max_bytes == null || try(var.twin_ceilings.iri_max_bytes >= 256 && var.twin_ceilings.iri_max_bytes <= 16384, false)
    error_message = "twin_ceilings.iri_max_bytes is from 256 to 16384."
  }
}

# --- Bridge -----------------------------------------------------------------------------------------------------------

variable "bridge_domain" {
  description = "Public domain of the bridge. Defaults to a cleverapps.io subdomain built from name and a random suffix. A custom domain needs a DNS record that points to Clever Cloud."
  type        = string
  default     = null

  validation {
    condition     = var.bridge_domain == null || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", coalesce(var.bridge_domain, "-")))
    error_message = "bridge_domain is a lower-case domain name, such as sparql.example.com."
  }
}

variable "bridge_flavor" {
  description = "Instance size of the bridge. With the default limits of the bridge, its worst case is about 2.5 GiB of memory."
  type        = string
  default     = "M"

  validation {
    condition     = can(regex(local.instance_size_pattern, var.bridge_flavor))
    error_message = "bridge_flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }
}

variable "bridge_build_flavor" {
  description = "Instance size of the bridge build, which compiles the Rust program. Null: the same as bridge_flavor. A change deploys the bridge again."
  type        = string
  default     = null

  validation {
    condition     = var.bridge_build_flavor == null || can(regex(local.instance_size_pattern, coalesce(var.bridge_build_flavor, "-")))
    error_message = "bridge_build_flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }
}

variable "reader_username" {
  description = "Client account of the bridge that reads (SPARQL_USER)."
  type        = string
  default     = "reader"

  validation {
    condition     = can(regex(local.client_account_pattern, var.reader_username))
    error_message = "reader_username is 2 to 32 lower-case letters, digits, underscores and hyphens, starting with a letter."
  }
}

variable "writer_username" {
  description = "Client account of the bridge that writes (SPARQL_WRITE_USER), such as writer. Null (default): the bridge refuses every write, and GreyCat has no write account."
  type        = string
  default     = null

  validation {
    condition     = var.writer_username == null || can(regex(local.client_account_pattern, coalesce(var.writer_username, "-")))
    error_message = "writer_username is 2 to 32 lower-case letters, digits, underscores and hyphens, starting with a letter."
  }
  validation {
    condition     = var.writer_username != var.reader_username
    error_message = "writer_username and reader_username are two different accounts."
  }
}

variable "bridge_settings" {
  description = "Further settings of the bridge, as BRIDGE_* environment variables (extensions/sparql/docs/settings.md#bridge). Refused here: the settings that the module sets (BRIDGE_PUBLIC_URL, BRIDGE_TRUSTED_PROXIES, BRIDGE_LISTEN_ADDRESS), the ceilings shared with GreyCat (twin_ceilings) and the test settings."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k in keys(var.bridge_settings) : can(regex("^BRIDGE_[A-Z0-9_]+$", k))])
    error_message = "bridge_settings keys are BRIDGE_* environment variable names."
  }
  validation {
    condition     = length(setintersection(keys(var.bridge_settings), concat(local.bridge_module_settings, keys(local.twin_ceilings)))) == 0
    error_message = "bridge_settings cannot set BRIDGE_PUBLIC_URL, BRIDGE_TRUSTED_PROXIES or BRIDGE_LISTEN_ADDRESS, which the module sets, nor BRIDGE_IRI_MAX_BYTES, BRIDGE_RESPONSE_MAX_MIB or BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB, set for both processes in twin_ceilings."
  }
  validation {
    condition     = alltrue([for k in keys(var.bridge_settings) : !can(regex(local.test_setting_pattern, k))])
    error_message = "bridge_settings cannot set a test setting (*_TEST*, such as BRIDGE_TEST_FEDERATION_HTTP): they serve local tests only."
  }
}

variable "bridge_rust_version" {
  description = "Rust release that compiles the bridge (rustup channel), pinned so that a build is the same from one deployment to the next. At least the rust-version of extensions/sparql/bridge/Cargo.toml."
  type        = string
  default     = "1.100.0"

  validation {
    condition     = can(regex("^1\\.[0-9]+\\.[0-9]+$", var.bridge_rust_version))
    error_message = "bridge_rust_version is a Rust release such as 1.100.0."
  }
}

# --- Automation application -------------------------------------------------------------------------------------------

variable "automate" {
  description = "The automation application, off when null (default). flavor: its instance size. tasks: the tools of extensions/sparql/tools it runs in order at start, such as [\"convert_turtle\", \"load_triples\"]; none: it waits. cellar_id: a Cellar add-on that holds the sources to load, linked to it. cellar_bucket: the bucket of those sources. settings: further environment variables of the tools. benchmark_queries_file: path of a benchmark query file on the machine that runs OpenTofu, such as examples/sparql/dbpedia/benchmark_queries.json, required by the benchmark task: the module puts it on the automation application and points BENCHMARK_QUERIES_FILE at it."
  type = object({
    flavor                 = optional(string, "S")
    tasks                  = optional(list(string), [])
    cellar_id              = optional(string)
    cellar_bucket          = optional(string)
    settings               = optional(map(string), {})
    benchmark_queries_file = optional(string)
  })
  default = null

  validation {
    condition     = var.automate == null || alltrue([for t in try(var.automate.tasks, []) : can(regex("^[a-z][a-z0-9_]{0,63}$", t))])
    error_message = "automate.tasks are names of the tools of extensions/sparql/tools, such as load_triples."
  }
  validation {
    condition     = var.automate == null || !contains(try(var.automate.tasks, []), "benchmark") || try(var.automate.benchmark_queries_file, null) != null
    error_message = "automate.tasks runs benchmark without automate.benchmark_queries_file: give the path of a benchmark query file, such as examples/sparql/dbpedia/benchmark_queries.json."
  }
  validation {
    condition     = try(var.automate.benchmark_queries_file, null) == null || try(length(filebase64(var.automate.benchmark_queries_file)) <= 87384 && can(jsondecode(file(var.automate.benchmark_queries_file))), false)
    error_message = "automate.benchmark_queries_file is the path of a readable JSON file of 64 KiB at most, relative to the folder where OpenTofu runs or absolute: it travels to the automation application in an environment variable."
  }
  validation {
    condition     = var.automate == null || try(var.automate.cellar_id, null) == null || can(regex("^cellar_[0-9a-f-]+$", coalesce(try(var.automate.cellar_id, null), "-")))
    error_message = "automate.cellar_id is the ID of a Cellar add-on: cellar_..."
  }
  validation {
    condition     = var.automate == null || alltrue([for k in keys(try(var.automate.settings, {})) : can(regex("^[A-Z][A-Z0-9_]*$", k)) && !contains(["TARGET_NAME", "TARGET_URL", "GC_AUTOMATE_PASSWORD", "CELLAR_BUCKET", "BENCHMARK_QUERIES_FILE"], k) && !startswith(k, "AUTOMATE_")])
    error_message = "automate.settings keys are environment variable names other than those the module sets, and none under AUTOMATE_, the prefix of the automation application."
  }
  validation {
    condition     = var.automate == null || can(regex(local.instance_size_pattern, try(var.automate.flavor, "-")))
    error_message = "automate.flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }
}
