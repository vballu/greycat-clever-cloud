# --- Patterns ---------------------------------------------------------------------------------------------------------

# Each form that several validations check is written here once, and read by all of them.
locals {
  instance_size_pattern    = "^(pico|nano|XS|S|M|L|XL|[2-9]XL)$" # a Clever Cloud instance size
  commit_pattern           = "^[0-9a-f]{40}$"                    # a full commit hash
  read_credentials_pattern = "^[^:\\s]+:[^\\s]+$"                # <account>:<token>
  key_pattern              = "^[^[:space:]]+$"                   # an S3 key: not empty, no space or line break
  role_pattern             = "^[a-z][a-z0-9_]{0,63}$"            # a role of the program
  test_setting_pattern     = "_TEST(_|$)"                        # a test setting, such as GC_TEST_CLOCK_FILE
}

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
  description = "Clever Cloud region for every resource."
  type        = string
  default     = "par"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,31}$", var.region))
    error_message = "region is a Clever Cloud region code, such as par: lower-case letters, digits and hyphens."
  }
}

variable "name" {
  description = "Prefix for the names of the applications, add-ons and Network Group of this installation."
  type        = string
  default     = "greycat"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name))
    error_message = "name is 2 to 21 lower-case letters, digits and hyphens, starting with a letter."
  }
}

variable "network_group" {
  description = "Private network of GreyCat. {} (default): the module creates a Network Group of this installation alone, <name>-network. { id = \"ng_...\" }: GreyCat joins that existing group. null: no private network; GreyCat is then reachable through public_domain only, or not at all."
  type = object({
    id = optional(string)
  })
  default = {}

  validation {
    condition     = try(var.network_group.id, null) == null || can(regex("^ng_[0-9a-f-]+$", coalesce(try(var.network_group.id, null), "-")))
    error_message = "network_group.id is the ID of a Network Group: ng_..."
  }
}

variable "public_domain" {
  description = "Public domain of GreyCat, over HTTPS, such as greycat.example.com or <name>.cleverapps.io. Null (default): no public domain. A public domain opens to the whole Internet the login of GreyCat, which has no brake against password guessing, and the functions open to anonymous users."
  type        = string
  default     = null

  validation {
    condition     = var.public_domain == null || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", coalesce(var.public_domain, "-")))
    error_message = "public_domain is a lower-case domain name, such as greycat.example.com."
  }
}

# --- Sources ----------------------------------------------------------------------------------------------------------

variable "code" {
  description = "This repository, deployed to the GreyCat and backup applications. repository: its git address, file:// or https://; a branch or a tag of it must point to the commit of the module code that OpenTofu runs, or the plan stops. commit: the full commit hash to deploy, a commit you have read: its scripts run next to the secrets of the applications, and the head of a branch would let whoever can push to it change what runs. version: optional name of a signed tag of the repository, such as v1.0.0: the tag must then be annotated, signed by a key of signers and point to commit. authentication: credentials for an https:// repository that needs them, as <account>:<password> or <account>:<token>, used by OpenTofu and by Clever Cloud to fetch the repository."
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
    condition     = can(regex(local.commit_pattern, var.code.commit))
    error_message = "code.commit is a full commit hash: 40 lower-case hexadecimal characters."
  }
  validation {
    condition     = var.code.version == null || (can(regex("^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$", coalesce(var.code.version, "-"))) && !strcontains(coalesce(var.code.version, "-"), ".."))
    error_message = "code.version is the name of a tag, such as v1.0.0."
  }
  validation {
    condition     = var.code.authentication == null || can(regex(local.read_credentials_pattern, coalesce(var.code.authentication, "-")))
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

variable "program" {
  description = "The GCL program that GreyCat runs: the folder of its project.gcl. folder alone: a folder of this repository at code.commit, from its root, such as examples/hello. repository and commit: the program comes from that git repository (https://), at that full commit hash, and folder is a folder inside it (. for its root)."
  type = object({
    repository = optional(string)
    commit     = optional(string)
    folder     = optional(string, ".")
  })
  default = { folder = "examples/hello" }

  validation {
    condition     = (var.program.repository == null) == (var.program.commit == null)
    error_message = "program.repository and program.commit go together: both, or neither for a folder of this repository."
  }
  validation {
    condition     = var.program.repository == null || can(regex("^https://[^\\s]+$", coalesce(var.program.repository, "-")))
    error_message = "program.repository is an https:// git address: the instance fetches the program from it."
  }
  validation {
    condition     = var.program.commit == null || can(regex(local.commit_pattern, coalesce(var.program.commit, "-")))
    error_message = "program.commit is a full commit hash: 40 lower-case hexadecimal characters."
  }
  validation {
    condition     = can(regex("^[A-Za-z0-9._][A-Za-z0-9._/-]*$", var.program.folder)) && !contains(split("/", var.program.folder), "..")
    error_message = "program.folder is a relative path inside its repository, without .."
  }
  validation {
    condition     = var.program.repository != null || !contains([".", "deploy", "scripts", "tests", "docs"], split("/", var.program.folder)[0])
    error_message = "Without program.repository, program.folder is a folder of a program in this repository, such as examples/hello: not its root, nor a folder under deploy/, scripts/, tests/ or docs/."
  }
}

variable "program_authentication" {
  description = "Read credentials for a private program repository, as <account>:<token>. They go to the GreyCat application, which fetches the program at build time: use a read-only token of that repository alone."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = var.program_authentication == null || can(regex(local.read_credentials_pattern, coalesce(var.program_authentication, "-")))
    error_message = "program_authentication is <account>:<token>: an account, and a read token of the program repository."
  }
}

# --- GreyCat ----------------------------------------------------------------------------------------------------------

variable "accounts" {
  description = "Accounts of the program, by name, each with its role: a @role of the program. Several accounts may share a role. The launcher sets every account at every start, each with a password generated by OpenTofu for this installation."
  type        = map(string)
  default     = { sensor = "sensor", reader = "reader" }

  validation {
    condition     = alltrue([for a, r in var.accounts : can(regex("^[a-z][a-z0-9_]{1,31}$", a)) && can(regex(local.role_pattern, r))])
    error_message = "accounts are names of 2 to 32 lower-case letters, digits and underscores, starting with a letter, each with a role name of the same form."
  }
  validation {
    condition     = length(setintersection(keys(var.accounts), ["admin", "root"])) == 0
    error_message = "admin and root are accounts of the launcher and of GreyCat."
  }
  validation {
    # The password of an account is GC_<ACCOUNT>_PASSWORD: it must not fall on a setting that the launcher reserves,
    # such as GC_WARM_UP_PASSWORD, the password of the warm-up.
    condition     = length(setintersection([for a, _ in var.accounts : "GC_${upper(a)}_PASSWORD"], ["GC_ADMIN_PASSWORD", "GC_WARM_UP_PASSWORD"])) == 0
    error_message = "warm_up is refused as an account: its password setting, GC_WARM_UP_PASSWORD, is reserved by the launcher for the warm-up."
  }
}

variable "admin_role" {
  description = "Role of the admin account, the account of the operator for the Explorer: a choice of the installation. A role of the program that grants only what the operator needs, such as a read role. admin, the role of GreyCat that every program has, grants every power: give it only when the operator needs it."
  type        = string
  default     = "reader"

  validation {
    condition     = can(regex(local.role_pattern, var.admin_role))
    error_message = "admin_role is a role name: lower-case letters, digits and underscores."
  }
}

variable "start_check" {
  description = "Optional function of the program, such as module::function, that returns \"registrations: complete\" once main has registered everything. The launcher calls it with the root token once GreyCat answers, and stops the start, before any account is set, if it does not say so in time."
  type        = string
  default     = null

  validation {
    condition     = var.start_check == null || can(regex("^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*){1,2}$", coalesce(var.start_check, "-")))
    error_message = "start_check is the name of a function, such as module::function."
  }
}

# The prefixes of the launcher, of its lock, of GreyCat, of the platform and of this module: no setting of the program
# uses them, and the program declares none of them to the launcher. Read by the validations of launcher and of
# program_settings; docs/how-it-works.md lists them.
locals {
  reserved_prefixes = ["GC_", "GREYCAT_", "PROJECT_", "LOCK_", "CC_", "INSTANCE_", "APP_", "PROGRAM_", "SCENARIO_", "BACKUP_", "RESTIC_", "CELLAR_"]
}

variable "launcher" {
  description = "What else the program declares to the launcher (its contract: deploy/launcher/README.md). prefixes: the prefixes of the settings of the program, such as SENSORS_, that the launcher checks like GC_: a setting under one of them that the program does not declare stops the start. settings: the names declared under them. ceilings: whole numbers, 0 included. ranges: NAME:lowest:highest, a whole number in that range. build_hook: a script of the program folder that the build runs before the GCL tests. checksums_file: a file of the program folder that holds the SHA-256 checksums of the GreyCat archives, in place of those of the launcher. files_on_store: true puts the files/ folder of GreyCat on the FS Bucket, in store/files, where it outlives a deployment. warm_up: a function called with each line of file after each start, when greycat_settings sets GC_WARM_UP to 1; account is an account of accounts, arguments the fixed JSON arguments after the line."
  type = object({
    prefixes       = optional(list(string), [])
    settings       = optional(list(string), [])
    ceilings       = optional(list(string), [])
    ranges         = optional(list(string), [])
    build_hook     = optional(string)
    checksums_file = optional(string)
    files_on_store = optional(bool, false)
    warm_up = optional(object({
      function  = string
      arguments = optional(string)
      account   = string
      file      = string
    }))
  })
  default = { prefixes = ["SENSORS_"], ranges = ["SENSORS_VALUE_MAX:1:1000000000"] }

  validation {
    condition     = alltrue([for p in var.launcher.prefixes : can(regex("^[A-Z][A-Z0-9]{0,31}_$", p)) && !contains(local.reserved_prefixes, p)])
    error_message = "launcher.prefixes are prefixes such as SENSORS_ (upper-case letters and digits, then _), none of the launcher, its lock (LOCK_), GreyCat, the platform or this module (docs/how-it-works.md of deploy/linux lists them)."
  }
  validation {
    condition = alltrue([
      for n in concat(var.launcher.settings, var.launcher.ceilings, [for r in var.launcher.ranges : split(":", r)[0]]) :
      can(regex("^[A-Z][A-Z0-9_]{0,127}$", n)) && anytrue([for p in var.launcher.prefixes : startswith(n, p)])
    ]) && alltrue([for r in var.launcher.ranges : can(regex("^[A-Z][A-Z0-9_]*:[0-9]{1,12}:[0-9]{1,12}$", r))])
    error_message = "launcher.settings, ceilings and ranges name settings under one of launcher.prefixes; a range is NAME:lowest:highest."
  }
  validation {
    condition = alltrue([
      for f in compact([var.launcher.build_hook, var.launcher.checksums_file, try(var.launcher.warm_up.file, null)]) :
      can(regex("^[A-Za-z0-9_][A-Za-z0-9._/-]{0,255}$", f)) && !contains(split("/", f), "..")
    ])
    error_message = "launcher.build_hook, checksums_file and warm_up.file are paths inside the program folder, without .."
  }
}

variable "greycat_flavor" {
  description = "Instance size of the GreyCat application. GreyCat holds greycat_cache in memory, plus its workers."
  type        = string
  default     = "S"

  validation {
    condition     = can(regex(local.instance_size_pattern, var.greycat_flavor))
    error_message = "greycat_flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }
}

variable "greycat_build_flavor" {
  description = "Instance size of the GreyCat build, which installs GreyCat, compiles the program and runs its tests. Null (default): the larger of S and greycat_flavor, as GCL tests soon run out of memory on the 1 GiB of an XS: the build runs on the GreyCat instance itself from S up, and on an S build instance below. A change deploys GreyCat again."
  type        = string
  default     = null

  validation {
    condition     = var.greycat_build_flavor == null || can(regex(local.instance_size_pattern, coalesce(var.greycat_build_flavor, "-")))
    error_message = "greycat_build_flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }
}

variable "greycat_cache" {
  description = "Cache of GreyCat (GC_CACHE), such as 1GB. It stays under the memory of greycat_flavor."
  type        = string
  default     = "1GB"

  validation {
    condition     = can(regex("^[1-9][0-9]{0,5}(KB|MB|GB|TB)$", var.greycat_cache))
    error_message = "greycat_cache is a size such as 1GB: a number, then KB, MB, GB or TB."
  }
}

variable "greycat_settings" {
  description = "Further settings of the launcher and of GreyCat, as GC_* and GREYCAT_* environment variables that the launcher accepts, such as GREYCAT_REQUEST_TTL or GC_STORE_SIZE. Refused here: the store, the cache and the passwords, which the module sets; the admin role, set through admin_role; the port, fixed by the platform; and the test settings of the launcher."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k in keys(var.greycat_settings) : can(regex("^(GC|GREYCAT)_[A-Z0-9_]+$", k))])
    error_message = "greycat_settings keys are GC_* or GREYCAT_* environment variable names."
  }
  validation {
    condition     = alltrue([for k in keys(var.greycat_settings) : !contains(["GC_STORE_DIR", "GC_CACHE", "GC_PORT", "GC_ADMIN_ROLE"], k) && !endswith(k, "_PASSWORD")])
    error_message = "greycat_settings cannot set GC_STORE_DIR, GC_CACHE or a password, which the module sets, GC_ADMIN_ROLE, set through admin_role, nor GC_PORT, fixed by the platform."
  }
  validation {
    condition     = alltrue([for k in keys(var.greycat_settings) : !can(regex(local.test_setting_pattern, k))])
    error_message = "greycat_settings cannot set a test setting of the launcher (*_TEST*, such as GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM): they serve local tests only."
  }
  validation {
    condition     = startswith(lookup(var.greycat_settings, "GC_RESTORE_URL", "file://"), "file://")
    error_message = "greycat_settings.GC_RESTORE_URL is a file:// address: greycat_settings is not handled as a secret: nothing marks it as sensitive, and clever env shows it as it is, so a signed link, or any other secret, never goes in it."
  }
}

variable "program_settings" {
  description = "Environment variables that the program reads. Their names use none of the prefixes of the launcher, of its lock, of GreyCat, of the platform or of this module (docs/how-it-works.md of deploy/linux lists them), and no test setting (*_TEST*). Under a prefix of launcher.prefixes, the launcher refuses a name that launcher does not declare."
  type        = map(string)
  default     = { SENSORS_VALUE_MAX = "1000" }

  validation {
    condition = alltrue([
      for k in keys(var.program_settings) : can(regex("^[A-Z][A-Z0-9_]*$", k)) && !anytrue([for p in local.reserved_prefixes : startswith(k, p)])
    ])
    error_message = "program_settings keys are upper-case environment variable names without a prefix of the launcher, its lock (LOCK_), GreyCat, the platform or this module (docs/how-it-works.md of deploy/linux lists them)."
  }
  validation {
    condition     = alltrue([for k in keys(var.program_settings) : !can(regex(local.test_setting_pattern, k))])
    error_message = "program_settings cannot set a test setting (*_TEST*): they serve local tests only."
  }
}

# --- Backups ----------------------------------------------------------------------------------------------------------

variable "backup" {
  description = "Scheduled backups, off when null (default). interval_hours: hours between two full archives. keep_daily, keep_weekly, keep_monthly: restic retention. check_interval_hours: hours between two checks of 5 % of the repository data. max_age_hours: age of the last snapshot after which every round reports an alert and fails; a snapshot takes the date of its archive, so leave, beyond interval_hours, the time to make an archive and to send it. send_timeout_hours: hours after which the send of one archive, or one command of clevercloud/restic.sh, is stopped, 6 by default, from 1 to 168. flavor: instance size of the backup application. compression: restic compression, auto (default), max or off (off leaves the data uncompressed); it needs repository format 2, which every repository that the backup application creates has; the snapshots are encrypted in every case. repository: your own S3 bucket for the restic repository, in place of the Cellar add-on that the module creates otherwise; endpoint is its https:// address, such as https://s3.example.test, bucket the existing bucket, prefix the folder of the repository inside it (name by default, so that two installations never share a repository by chance), region the region the S3 service asks for, if any; its keys go in backup_repository_key_id and backup_repository_key_secret."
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

  validation {
    condition     = var.backup == null || try(var.backup.send_timeout_hours >= 1 && var.backup.send_timeout_hours <= 168 && floor(var.backup.send_timeout_hours) == var.backup.send_timeout_hours, false)
    error_message = "backup.send_timeout_hours is a whole number of hours from 1 to 168."
  }
  validation {
    condition     = var.backup == null || can(regex(local.instance_size_pattern, try(var.backup.flavor, "-")))
    error_message = "backup.flavor is a Clever Cloud instance size, such as nano, XS, S, M, L, XL or 2XL."
  }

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
    error_message = "backup.max_age_hours is longer than backup.interval_hours: otherwise every round reports an alert."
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
    error_message = "backup.repository.prefix is a folder inside the bucket, such as greycat/restic: letters, digits, dots, hyphens and underscores, separated by /, without .."
  }
  validation {
    condition     = try(var.backup.repository.region, null) == null || can(regex("^[A-Za-z0-9-]{1,64}$", coalesce(try(var.backup.repository.region, null), "-")))
    error_message = "backup.repository.region is the name of a region, such as eu-west-1: letters, digits and hyphens."
  }
}

variable "backup_repository_key_id" {
  description = "Access key of backup.repository, your own S3 bucket. Required with backup.repository, refused without it: the Cellar add-on that the module creates otherwise brings its own keys. Give each installation a key of its own, limited to its bucket, or to its prefix when the bucket is shared; never the same key to two installations."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = (var.backup_repository_key_id == null) == (try(var.backup.repository, null) == null)
    error_message = "backup_repository_key_id goes with backup.repository: both, or neither."
  }
  validation {
    condition     = var.backup_repository_key_id == null || can(regex(local.key_pattern, var.backup_repository_key_id))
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
    condition     = var.backup_repository_key_secret == null || can(regex(local.key_pattern, var.backup_repository_key_secret))
    error_message = "backup_repository_key_secret must not be empty, and must hold no space or line break."
  }
}

variable "backup_repository_password" {
  description = "Password of a restic repository that already exists in backup.repository, such as the repository of an earlier installation. Null (default): the module generates one, which tofu output -raw restic_password reads. A repository created with another password does not open with the generated one: the backup application then stops on start-up. Refused without backup.repository: the Cellar add-on that the module creates is always new, and gets a password of its own, never one copied from another installation."
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = length(var.backup_repository_password == null ? "-" : var.backup_repository_password) > 0
    error_message = "backup_repository_password must not be empty."
  }
  validation {
    condition     = var.backup_repository_password == null || try(var.backup.repository, null) != null
    error_message = "backup_repository_password goes with backup.repository: it opens a repository that already exists, and the Cellar add-on of the module is always new, with a password of its own."
  }
}

variable "restic_release" {
  description = "restic release installed on the backup application, and the SHA-256 checksum of its linux_amd64 archive, from the SHA256SUMS file of the release. Null takes the default: a root configuration passes its own null through."
  type = object({
    version = string
    sha256  = string
  })
  nullable = false
  default = {
    version = "0.20.0"
    sha256  = "0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7"
  }

  validation {
    condition     = can(regex("^0\\.(1[7-9]|[2-9][0-9])\\.[0-9]+$", var.restic_release.version)) && can(regex("^[0-9a-f]{64}$", var.restic_release.sha256))
    error_message = "restic_release.version is 0.17.0 or a later 0.x release (backup --stdin-from-command), and restic_release.sha256 is 64 lower-case hexadecimal characters."
  }
}

# --- Data -------------------------------------------------------------------------------------------------------------

variable "force_destroy_data" {
  description = "Allows destroy to delete the FS Bucket (store and archives) and the backup Cellar add-on. Set it to true and run apply before destroy. A bucket of backup.repository is never emptied or deleted."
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
