# --- Clever Cloud ---------------------------------------------------------------------------------------------------

variable "organisation" {
  description = "ID of the Clever Cloud organisation that holds every resource: orga_..., or user_... for a personal space."
  type        = string

  validation {
    condition     = can(regex("^(orga|user)_[0-9a-f-]+$", var.organisation))
    error_message = "organisation is an organisation ID: orga_..., or user_... for a personal space."
  }
}

variable "clever_token" {
  description = "OAuth token of the Clever Cloud account (clever login). A local-exec step signs its Clever Cloud API request with it, once, to turn zero-downtime deployment off."
  type        = string
  sensitive   = true
}

variable "clever_secret" {
  description = "OAuth secret paired with clever_token."
  type        = string
  sensitive   = true
}

variable "region" {
  description = "Clever Cloud region for every resource."
  type        = string
  default     = "par"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,31}$", var.region))
    error_message = "region is a Clever Cloud region code, such as par: lower-case letters, digits and hyphens."
  }
}

variable "name" {
  description = "Prefix for the names of the application, the FS Bucket and the Network Group of this installation."
  type        = string
  default     = "oxigraph"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name))
    error_message = "name is 2 to 21 lower-case letters, digits and hyphens, starting with a letter."
  }
}

variable "network_group" {
  description = "Private network of the gate. {} (default): the module creates a Network Group of this installation alone, <name>-network. { id = \"ng_...\" }: the application joins that existing group. null: no private network; the gate is then reachable through public_access only, or not at all. Members of the group reach the gate at the private_url output."
  type = object({
    id = optional(string)
  })
  default = {}

  validation {
    condition     = try(var.network_group.id, null) == null || can(regex("^ng_[0-9a-f-]+$", coalesce(try(var.network_group.id, null), "-")))
    error_message = "network_group.id is the ID of a Network Group: ng_..."
  }
}

variable "public_access" {
  description = "Serves the gate on a public HTTPS domain (oxigraph_domain). False (default): the application has no domain at all, and is reached inside network_group only. A public domain opens the password gate to the whole Internet."
  type        = bool
  default     = false
}

variable "oxigraph_domain" {
  description = "Public domain of the gate. Defaults to a cleverapps.io subdomain built from name and a random suffix. A custom domain needs a DNS record that points to Clever Cloud. Ignored when public_access is false."
  type        = string
  default     = null

  validation {
    condition     = var.oxigraph_domain == null || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", coalesce(var.oxigraph_domain, "-")))
    error_message = "oxigraph_domain is a lower-case domain name, such as sparql.example.com."
  }
}

# --- Sources ----------------------------------------------------------------------------------------------------------

variable "code" {
  description = "This repository, deployed to the Oxigraph application. repository: its git address, file:// or https://; a branch or a tag of it must point to the commit of the module code that OpenTofu runs, or the plan stops. commit: the full commit hash to deploy, a commit you have read: its scripts run next to the secrets of the application, and the head of a branch would let whoever can push to it change what runs. version: optional name of a signed tag of the repository, such as v1.0.0: the tag must then be annotated, signed by a key of signers and point to commit. authentication: credentials for an https:// repository that needs them, as <account>:<password> or <account>:<token>, used by OpenTofu and by Clever Cloud to fetch the repository."
  type = object({
    repository     = string
    commit         = string
    version        = optional(string)
    authentication = optional(string)
  })
  sensitive = true

  validation {
    condition     = can(regex("^(file|https)://[^\\s]+$", var.code.repository))
    error_message = "code.repository is a file:// or https:// git address."
  }
  validation {
    condition     = !can(regex("^[a-z]+://[^/]*@", var.code.repository))
    error_message = "code.repository holds no credentials before its host (<account>@): give them in code.authentication."
  }
  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.code.commit))
    error_message = "code.commit is a full commit hash: 40 lower-case hexadecimal characters."
  }
  validation {
    condition     = var.code.version == null || (can(regex("^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$", coalesce(var.code.version, "-"))) && !strcontains(coalesce(var.code.version, "-"), ".."))
    error_message = "code.version is the name of a tag, such as v1.0.0."
  }
  validation {
    condition     = var.code.authentication == null || can(regex("^[^:\\s]+:[^\\s]+$", coalesce(var.code.authentication, "-")))
    error_message = "code.authentication is <account>:<password> or <account>:<token>."
  }
}

variable "signers" {
  description = "Keys allowed to sign the tags of this repository, in the allowed signers format of ssh-keygen: one line per key, such as <email> namespaces=\"git\" ssh-ed25519 AAAA... Required with code.version, unused without it."
  type        = string
  default     = null

  validation {
    condition     = var.signers == null || length(trimspace(coalesce(var.signers, " "))) > 0
    error_message = "signers holds at least one key."
  }
}

# --- Application ----------------------------------------------------------------------------------------------------

variable "oxigraph_release" {
  description = "Oxigraph release installed on the application, and the SHA-256 checksum of its oxigraph_v<version>_x86_64_linux_gnu binary, from the release page. A 0.5.x release: the command line options that run.sh uses."
  type = object({
    version = string
    sha256  = string
  })
  default = {
    version = "0.5.13"
    sha256  = "05f54af6d7ebd73888a600bcf25017ef304c51726428f6dae10d32e9185618be"
  }

  validation {
    condition     = can(regex("^0\\.5\\.[0-9]+$", var.oxigraph_release.version)) && can(regex("^[0-9a-f]{64}$", var.oxigraph_release.sha256))
    error_message = "oxigraph_release.version is a 0.5.x release, and oxigraph_release.sha256 is 64 lower-case hexadecimal characters."
  }
}

variable "oxigraph_flavor" {
  description = "Instance size of the application. Oxigraph keeps its indexes on disk and uses the memory as cache: a larger store, or heavier queries, need a larger size."
  type        = string
  default     = "XS"

  validation {
    condition     = can(regex("^(pico|nano|XS|S|M|L|XL|[2-9]XL)$", var.oxigraph_flavor))
    error_message = "oxigraph_flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }
}

variable "start_seconds" {
  description = "Longest wait, in seconds, for Oxigraph to answer once it opens the store, past which the start stops. A large store takes longer to open."
  type        = number
  default     = 120

  validation {
    condition     = var.start_seconds >= 10 && var.start_seconds <= 3600 && floor(var.start_seconds) == var.start_seconds
    error_message = "start_seconds is a whole number of seconds from 10 to 3600."
  }
}

variable "writable" {
  description = <<-EOT
    Serves the store read-write (oxigraph serve) instead of read-only (oxigraph serve-read-only).
    Oxigraph does not detect conflicts between writers: concurrent updates of the same values can be lost
    (docs/operations.md, Writing). Refused with backup: a writable store has no backup (docs/operations.md, Limits).
  EOT
  type        = bool
  default     = false

  validation {
    condition = !(var.writable && var.backup != null)
    error_message = join(" ", [
      "writable and backup cannot go together: oxigraph backup copies the store without the writes that RocksDB",
      "still holds in its journal, so the snapshot would miss the latest writes, with no error.",
      "See docs/operations.md, Limits.",
    ])
  }
}

variable "union_default_graph" {
  description = "Makes the default graph of queries the union of all graphs (--union-default-graph). When false, the default graph is the default graph of the store only."
  type        = bool
  default     = false
}

variable "query_page" {
  description = <<-EOT
    Relays the query page of Oxigraph on / behind the password, instead of the line of text of the gate. Meant for a
    login proxy that reaches the gate over the Network Group, such as Otoroshi (docs/operations.md, Opening the query page).
    Refused with public_access: a browser resends Basic credentials on cross-site requests, links and redirections.
  EOT
  type        = bool
  default     = false

  validation {
    condition = !(var.query_page && var.public_access)
    error_message = join(" ", [
      "query_page and public_access cannot go together: the query page is opened through a login proxy that reaches",
      "the gate over the Network Group, never by a browser that holds the password of a public address, since a browser",
      "resends Basic credentials on cross-site requests, links and redirections.",
      "See docs/operations.md, Opening the query page.",
    ])
  }
}

variable "username" {
  description = "Account that the password gate asks for. Its password is generated, and read with tofu output -raw password."
  type        = string
  default     = "reader"

  validation {
    condition     = can(regex("^[a-z][a-z0-9_-]{1,31}$", var.username))
    error_message = "username is 2 to 32 lower-case letters, digits, underscores and hyphens, starting with a letter."
  }
}

# --- Cellar: loading, and backup by default -------------------------------------------------------------------------

variable "cellar" {
  description = "Existing Cellar add-on linked to the application, for loading, and for the backup without backup.repository. id: ID of the add-on (cellar_... or addon_...). bucket: its bucket that holds the datasets to load, and the backups in restic/<name>. When null (default), nothing is loaded."
  type = object({
    id     = string
    bucket = string
  })
  default = null

  validation {
    condition     = var.cellar == null || (can(regex("^(cellar|addon)_[0-9a-f-]+$", try(var.cellar.id, ""))) && can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", try(var.cellar.bucket, ""))))
    error_message = "cellar.id is the ID of a Cellar add-on (cellar_... or addon_...), and cellar.bucket a bucket name: 3 to 63 lower-case letters, digits, dots and hyphens."
  }
}

variable "load" {
  description = "Data sets loaded from the Cellar bucket at every start, with the bulk loader of Oxigraph. sources: each N-Triples file (.nt or .nt.gz), or each prefix that ends with / (every .nt and .nt.gz under it), with the IRI of the named graph it goes into. A file already loaded is never loaded again. optimize: optimises the store after a start that loaded files. step_hours: longest time of one oxigraph load (one file) and of oxigraph optimize, past which the start stops (6 by default). Needs cellar."
  type = object({
    sources = list(object({
      graph  = string
      source = string
    }))
    optimize   = optional(bool, true)
    step_hours = optional(number, 6)
  })
  default = null

  validation {
    condition     = var.load == null || (length(try(var.load.sources, [])) > 0 && alltrue([for s in try(var.load.sources, []) : can(regex("^[A-Za-z][A-Za-z0-9+.-]*:[^\\s<>\"{}|\\\\^`]+$", s.graph)) && can(regex("^[^/\\s][^\\s]*$", s.source))]))
    error_message = "load.sources lists one or more { graph, source }: graph is an absolute IRI, such as https://example.org/graph, and source a key or a prefix of the bucket, not starting with /."
  }
  validation {
    condition     = var.load == null || try(var.load.step_hours >= 1 && var.load.step_hours <= 168 && floor(var.load.step_hours) == var.load.step_hours, false)
    error_message = "load.step_hours is a whole number of hours from 1 to 168: the longest time of one oxigraph load, or of oxigraph optimize."
  }
}

# --- Backups ----------------------------------------------------------------------------------------------------------

variable "backup" {
  description = "Scheduled backups of the store, off when null (default). interval_hours: hours between two snapshots. keep_daily, keep_weekly, keep_monthly: restic retention. check_interval_hours: hours between two checks of 5 % of the repository data. max_age_hours: age of the last snapshot after which every run reports an alert and fails; leave, beyond interval_hours, the time to copy the store and to send it. send_timeout_hours: longest time of one send, past which restic is stopped and the run fails (6 by default). compression: restic compression, auto (default), max or off (off leaves the data uncompressed); the snapshots are encrypted in every case. repository: your own S3 bucket for the restic repository, in place of the bucket of cellar, where the repository is otherwise restic/<name>; endpoint is its https:// address, such as https://s3.example.test, bucket the existing bucket, prefix the folder of the repository inside it (name by default, so that two installations never share a repository by chance), region the region the S3 service asks for, if any; its keys go in backup_repository_key_id and backup_repository_key_secret. Without repository, the backup needs cellar."
  type = object({
    interval_hours       = number
    keep_daily           = number
    keep_weekly          = number
    keep_monthly         = number
    check_interval_hours = number
    max_age_hours        = number
    send_timeout_hours   = optional(number, 6)
    compression          = optional(string, "auto")
    repository = optional(object({
      endpoint = string
      bucket   = string
      prefix   = optional(string)
      region   = optional(string)
    }))
  })
  default = null

  validation {
    condition = var.backup == null || alltrue([
      for v in [try(var.backup.interval_hours, 1), try(var.backup.check_interval_hours, 1), try(var.backup.max_age_hours, 1)] : v >= 1 && v <= 8760 && floor(v) == v
    ])
    error_message = "backup.interval_hours, check_interval_hours and max_age_hours are whole numbers of hours from 1 to 8760."
  }
  validation {
    condition = var.backup == null || alltrue([
      for v in [try(var.backup.keep_daily, 0), try(var.backup.keep_weekly, 0), try(var.backup.keep_monthly, 0)] : v >= 0 && v <= 1000 && floor(v) == v
    ]) && try(var.backup.keep_daily + var.backup.keep_weekly + var.backup.keep_monthly, 1) >= 1
    error_message = "backup.keep_daily, keep_weekly and keep_monthly are whole numbers from 0 to 1000, and keep at least one snapshot."
  }
  validation {
    condition     = var.backup == null || try(var.backup.max_age_hours > var.backup.interval_hours, true)
    error_message = "backup.max_age_hours is longer than backup.interval_hours: otherwise every run reports an alert."
  }
  validation {
    condition     = var.backup == null || try(var.backup.send_timeout_hours >= 1 && var.backup.send_timeout_hours <= 168 && floor(var.backup.send_timeout_hours) == var.backup.send_timeout_hours, false)
    error_message = "backup.send_timeout_hours is a whole number of hours from 1 to 168."
  }
  validation {
    condition     = var.backup == null || contains(["auto", "max", "off"], try(var.backup.compression, "auto"))
    error_message = "backup.compression is auto, max or off."
  }
  validation {
    condition     = try(var.backup.repository, null) == null || can(regex("^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:[0-9]{1,5})?$", var.backup.repository.endpoint))
    error_message = "backup.repository.endpoint is the https:// address of an S3 service in lower case, such as https://s3.example.test, with no path and no trailing slash: the keys never travel over plain HTTP."
  }
  validation {
    condition     = try(var.backup.repository, null) == null || alltrue([for p in try(regex(":([0-9]+)$", var.backup.repository.endpoint), []) : tonumber(p) >= 1 && tonumber(p) <= 65535])
    error_message = "backup.repository.endpoint has a port from 1 to 65535, or none."
  }
  validation {
    condition     = try(var.backup.repository, null) == null || (can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.backup.repository.bucket)) && !strcontains(try(var.backup.repository.bucket, "-"), "..") && !can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$", var.backup.repository.bucket)))
    error_message = "backup.repository.bucket is the name of an S3 bucket: 3 to 63 lower-case letters, digits, dots and hyphens, starting and ending with a letter or a digit, without .. and not shaped like an IP address."
  }
  validation {
    condition     = try(var.backup.repository.prefix, null) == null || (can(regex("^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$", var.backup.repository.prefix)) && !contains(split("/", coalesce(try(var.backup.repository.prefix, null), "-")), ".."))
    error_message = "backup.repository.prefix is a folder inside the bucket, such as oxigraph/restic: letters, digits, dots, hyphens and underscores, separated by /, without .."
  }
  validation {
    condition     = try(var.backup.repository.region, null) == null || can(regex("^[A-Za-z0-9-]{1,64}$", coalesce(try(var.backup.repository.region, null), "-")))
    error_message = "backup.repository.region is the name of a region, such as eu-west-1: letters, digits and hyphens."
  }
}

variable "backup_repository_key_id" {
  description = "Access key of backup.repository, your own S3 bucket. Required with backup.repository, refused without it: the Cellar add-on of cellar brings its own keys. Give each installation a key of its own, limited to its bucket, or to its prefix when the bucket is shared; never the same key to two installations."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = (var.backup_repository_key_id == null) == (try(var.backup.repository, null) == null)
    error_message = "backup_repository_key_id goes with backup.repository: both, or neither."
  }
  validation {
    condition     = var.backup_repository_key_id == null || can(regex("^[^[:space:]]+$", var.backup_repository_key_id))
    error_message = "backup_repository_key_id must not be empty, and must hold no space or line break."
  }
}

variable "backup_repository_key_secret" {
  description = "Secret key paired with backup_repository_key_id."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = (var.backup_repository_key_secret == null) == (try(var.backup.repository, null) == null)
    error_message = "backup_repository_key_secret goes with backup.repository: both, or neither."
  }
  validation {
    condition     = var.backup_repository_key_secret == null || can(regex("^[^[:space:]]+$", var.backup_repository_key_secret))
    error_message = "backup_repository_key_secret must not be empty, and must hold no space or line break."
  }
}

variable "backup_repository_password" {
  description = "Password of a restic repository that already exists in backup.repository, such as the repository of an earlier installation. Null (default): the module generates one, which tofu output -raw restic_password reads. A repository created with another password does not open with the generated one: every backup run then fails. Refused without backup.repository: the repository in the bucket of cellar gets a password of its own, never one copied from another installation."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = length(var.backup_repository_password == null ? "-" : var.backup_repository_password) > 0
    error_message = "backup_repository_password must not be empty."
  }
  validation {
    condition     = var.backup_repository_password == null || try(var.backup.repository, null) != null
    error_message = "backup_repository_password goes with backup.repository: it opens a repository that already exists, and the repository in the bucket of cellar gets a password of its own."
  }
}

variable "restic_release" {
  description = "restic release installed on the application for the backup, and the SHA-256 checksum of its linux_amd64 archive, from the SHA256SUMS file of the release."
  type = object({
    version = string
    sha256  = string
  })
  default = {
    version = "0.20.0"
    sha256  = "0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7"
  }

  validation {
    condition     = can(regex("^0\\.(1[7-9]|[2-9][0-9])\\.[0-9]+$", var.restic_release.version)) && can(regex("^[0-9a-f]{64}$", var.restic_release.sha256))
    error_message = "restic_release.version is 0.17.0 or a later 0.x release, and restic_release.sha256 is 64 lower-case hexadecimal characters."
  }
}

# --- Data -------------------------------------------------------------------------------------------------------------

variable "force_destroy_data" {
  description = "Lets destroy delete the application, the FS Bucket that holds the store, the Network Group of the module and the backup password. When false (default), destroy stops on its guards before anything is deleted. It takes effect at the next apply: set it and run apply before destroy. A bucket of backup.repository is never emptied or deleted."
  type        = bool
  default     = false
}

# --- Root configuration only ----------------------------------------------------------------------------------------

variable "state_passphrase" {
  description = "Passphrase that encrypts the state and plan files, 16 characters or more. It cannot be recovered: without it, the state cannot be decrypted."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.state_passphrase) >= 16
    error_message = "state_passphrase is 16 characters or more."
  }
}

variable "dedicated_cellar" {
  description = "Creates a Cellar add-on and a bucket for this installation, <name>-cellar and <name>-<random suffix>, and uses them instead of cellar. Upload the datasets to that bucket (docs/operations.md, Loading). This is the only source of the cellar_keys of the module here: with force_destroy_data, destroy empties that bucket, and never a bucket given as cellar."
  type        = bool
  default     = false

  validation {
    condition     = !(var.dedicated_cellar && var.cellar != null)
    error_message = "Set either dedicated_cellar or cellar, not both."
  }
}
