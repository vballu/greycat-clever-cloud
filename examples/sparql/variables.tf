# The settings of this example. The modules check every value: deploy/linux/variables.tf and
# extensions/sparql/deploy/variables.tf describe each of them.

variable "target" {
  description = "Where GreyCat runs: linux only, the one hosting tested with the SPARQL extension."
  type        = string

  validation {
    condition     = var.target == "linux"
    error_message = "The SPARQL example runs with target = linux only: the extension (bridge and automation application) is tested on Clever Cloud Linux applications, not on cke."
  }
}

variable "organisation" {
  description = "ID of the Clever Cloud organisation that holds every resource: orga_..., or user_... for a personal space."
  type        = string
}

variable "name" {
  description = "Prefix for the names of the resources of this installation."
  type        = string
  default     = "triplestore"
}

variable "region" {
  description = "Clever Cloud region."
  type        = string
  default     = "par"
}

variable "code" {
  description = "This repository, at the commit that is deployed: repository (https://, or file:// for a local clone), commit (40 hexadecimal characters, the tip of a branch or a tag of repository), optionally version (a signed tag that points to commit, checked against signers) and authentication (<account>:<token> for a private repository, best passed in TF_VAR_code)."
  type = object({
    repository     = string
    commit         = string
    version        = optional(string)
    authentication = optional(string)
  })
  sensitive = true
}

variable "signers" {
  description = "Keys allowed to sign code.version, in the allowed signers format of ssh-keygen. Needed with code.version only."
  type        = string
  default     = null
}

variable "public_domain" {
  description = "Public domain of GreyCat (linux). Null (default): GreyCat answers inside its Network Group only."
  type        = string
  default     = null
}

variable "network_group" {
  description = "Private network of GreyCat, the bridge and the automation application. {} (default): deploy/linux creates a Network Group of this installation alone, <name>-network. { id = \"ng_...\" }: they join that existing group. Null is refused: the bridge reaches GreyCat through this network only."
  type = object({
    id = optional(string)
  })
  default = {}

  validation {
    condition     = var.network_group != null
    error_message = "network_group is {} or { id = \"ng_...\" }: the bridge reaches GreyCat through the Network Group only."
  }
}

variable "greycat_flavor" {
  description = "Instance size of the GreyCat application. The reference figures come from a 3XL instance (16 cores, 32 GB)."
  type        = string
  default     = "M"
}

variable "greycat_build_flavor" {
  description = "Instance size of the GreyCat build. Null (default): the larger of S and greycat_flavor, as the GCL tests of the engine run out of memory on the 1 GiB of an XS."
  type        = string
  default     = null
}

variable "greycat_cache" {
  description = "Cache of GreyCat (GC_CACHE), such as 2GB. It stays under the memory of greycat_flavor."
  type        = string
  default     = "2GB"
}

variable "greycat_settings" {
  description = "Further GC_* and GREYCAT_* settings of GreyCat and its launcher, such as GREYCAT_REQUEST_TTL. deploy/linux checks them, and its variables.tf lists those it refuses."
  type        = map(string)
  default     = {}
}

variable "triplestore_settings" {
  description = "TRIPLESTORE_ ceilings and ranges of the engine, such as TRIPLESTORE_READ_WEIGHT_PERCENT, with whole numbers as values (extensions/sparql/docs/settings.md). They go to GreyCat through program_settings of extensions/sparql/deploy, which checks them."
  type        = map(string)
  default     = {}
}

variable "force_destroy_data" {
  description = "Allows destroy to delete the stored data (FS Bucket). Set it to true and run apply before destroy."
  type        = bool
  default     = false
}

# --- SPARQL extension -----------------------------------------------------------------------------------------------

variable "bridge_domain" {
  description = "Public domain of the bridge. Null (default): a cleverapps.io subdomain built from name."
  type        = string
  default     = null
}

variable "bridge_flavor" {
  description = "Instance size of the bridge."
  type        = string
  default     = "M"
}

variable "bridge_build_flavor" {
  description = "Instance size of the bridge build, which compiles the Rust program. Null (default): the same as bridge_flavor."
  type        = string
  default     = null
}

variable "bridge_settings" {
  description = "Further BRIDGE_* settings of the bridge, such as BRIDGE_CORS_ORIGIN (extensions/sparql/docs/settings.md#bridge). This example always sets BRIDGE_UNION_DEFAULT_GRAPH to 1 and refuses that key here. BRIDGE_ENGINE is refused while benchmark is set: the benchmark compares the embedded engine on /sparql with the native one. extensions/sparql/deploy checks the others, and its variables.tf lists those it refuses."
  type        = map(string)
  default     = {}
  nullable    = false

  validation {
    condition     = !contains(keys(var.bridge_settings), "BRIDGE_UNION_DEFAULT_GRAPH")
    error_message = "bridge_settings cannot set BRIDGE_UNION_DEFAULT_GRAPH, which this example sets to 1: the benchmark queries name no graph and read the union of the named graphs."
  }
  validation {
    condition     = var.benchmark == null || !contains(keys(var.bridge_settings), "BRIDGE_ENGINE")
    error_message = "bridge_settings cannot set BRIDGE_ENGINE while benchmark is set: the benchmark compares the embedded engine on /sparql with the native one on /greycat/sparql."
  }
}

variable "automate" {
  description = "The automation application, off when null (default). flavor: its instance size. tasks: the tools of extensions/sparql/tools it runs in order at start, such as [\"bulk_sort\", \"bulk_load\", \"verify\"]. cellar_id and cellar_bucket: the Cellar add-on and bucket of the datasets. settings: the environment of the tools (the tutorials of this folder)."
  type = object({
    flavor        = optional(string, "S")
    tasks         = optional(list(string), [])
    cellar_id     = optional(string)
    cellar_bucket = optional(string)
    settings      = optional(map(string), {})
  })
  default = null
}

variable "benchmark" {
  description = "Benchmark settings added to the automation application, off when null (default). bridge_url: tofu output -raw bridge_private_url after a first apply. queries_file: a query file of this folder, such as eurovoc/benchmark_queries.json. run: the name of the results folder. long: true runs the long queries."
  type = object({
    bridge_url   = string
    queries_file = string
    run          = optional(string)
    long         = optional(bool, false)
  })
  default = null

  validation {
    condition     = var.benchmark == null || startswith(try(var.benchmark.bridge_url, ""), "http://")
    error_message = "benchmark.bridge_url is the value of tofu output -raw bridge_private_url, an http:// address inside the Network Group: never a public address."
  }
  validation {
    condition     = var.benchmark == null || try(fileexists(var.benchmark.queries_file), false)
    error_message = "benchmark.queries_file is not a file: give a query file of this folder, such as eurovoc/benchmark_queries.json."
  }
  validation {
    condition     = var.benchmark == null || var.benchmark_password != null
    error_message = "benchmark is set without benchmark_password: export TF_VAR_benchmark_password=\"$(tofu output -raw reader_password)\"."
  }
  validation {
    condition     = var.benchmark == null || var.automate != null
    error_message = "benchmark is set without automate: the benchmark runs in the automation application, so set automate too."
  }
}

variable "benchmark_password" {
  description = "Password of the reader account, for the benchmark: tofu output -raw reader_password after a first apply. Passed as TF_VAR_benchmark_password."
  type        = string
  default     = null
  sensitive   = true
}

variable "reader_username" {
  description = "Reader account of the bridge, also used by the benchmark."
  type        = string
  default     = "reader"
}

variable "writer_username" {
  description = "Client account of the bridge that writes, such as writer: SPARQL updates are then accepted on /sparql with it, and GreyCat gets its writer account. Null (default): the bridge refuses every write. Its password: tofu output -raw writer_password. extensions/sparql/deploy checks its form."
  type        = string
  default     = null
}

variable "editor" {
  description = "An Explorer account editor in GreyCat, role full_admin: every permission of the triple store (read, write, load, maintenance, revoke) and GreyCat's admin and world. It can create, change and remove accounts and reset their passwords (writer's included, which writes without the bridge quota), back up and export the whole store, and give itself a ten-year session. Its password: tofu output -json account_passwords | jq -r .editor. false (default): the account is not set up; one set up earlier stays in GreyCat, with any account it created, until removed with runtime::Identity::remove (README.md, Write, and the editor account). admin keeps the read-only viewer role either way."
  type        = bool
  default     = false
  nullable    = false
}

# --- Backups ----------------------------------------------------------------------------------------------------------

variable "backup" {
  description = "Scheduled backups of the store, off when null (default): the backup variable of deploy/linux, with every field of its type, which that module checks. repository: your own S3 bucket in place of the Cellar add-on of the module, with its keys in backup_repository_key_id and backup_repository_key_secret."
  type = object({
    interval_hours       = number
    keep_daily           = number
    keep_weekly          = number
    keep_monthly         = number
    check_interval_hours = number
    max_age_hours        = number
    send_timeout_hours   = optional(number, 6)
    flavor               = optional(string, "nano")
    compression          = optional(string, "auto")
    repository = optional(object({
      endpoint = string
      bucket   = string
      prefix   = optional(string)
      region   = optional(string)
    }))
  })
  default = null
}

variable "backup_repository_key_id" {
  description = "Access key of backup.repository: required with it, refused without it. Passed as TF_VAR_backup_repository_key_id, never in a file."
  type        = string
  default     = null
  sensitive   = true
}

variable "backup_repository_key_secret" {
  description = "Secret key paired with backup_repository_key_id. Passed as TF_VAR_backup_repository_key_secret, never in a file."
  type        = string
  default     = null
  sensitive   = true
}

variable "backup_repository_password" {
  description = "Password of a restic repository that already exists in backup.repository. Null (default): the module generates one. Passed as TF_VAR_backup_repository_password, never in a file."
  type        = string
  default     = null
  sensitive   = true
}

variable "restic_release" {
  description = "restic release of the backup application and the SHA-256 checksum of its linux_amd64 archive, { version, sha256 }. Null (default): the release of deploy/linux."
  type = object({
    version = string
    sha256  = string
  })
  default = null
}

# --- Secrets, passed as TF_VAR_* environment variables ------------------------------------------------------------

variable "clever_token" {
  description = "OAuth token of the Clever Cloud account (clever login), used by the provider."
  type        = string
  sensitive   = true
}

variable "clever_secret" {
  description = "OAuth secret paired with clever_token."
  type        = string
  sensitive   = true
}

variable "state_passphrase" {
  description = "Passphrase that encrypts the state and plan files, 16 characters or more. It cannot be recovered."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.state_passphrase) >= 16
    error_message = "state_passphrase is 16 characters or more."
  }
}
