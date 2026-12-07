# --- Patterns ---------------------------------------------------------------------------------------------------------

# Each form that several validations check is written here once, and read by all of them. A read credential is
# <account>:<token>; a git address is one that the pod fetches; a Kubernetes name is a DNS label.
locals {
  flavor_pattern            = "^(pico|nano|XS|S|M|L|XL|[2-9]XL)$"
  commit_pattern            = "^[0-9a-f]{40}$"
  https_git_address_pattern = "^https://[^\\s]+$"
  read_credentials_pattern  = "^[^:\\s]+:[^\\s]+$"
  role_pattern              = "^[a-z][a-z0-9_]{0,63}$"
  test_setting_pattern      = "_TEST(_|$)"
  kubernetes_name_pattern   = "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"
  memory_pattern            = "^([1-9][0-9]{0,5})(Mi|Gi)$"
  cache_pattern             = "^([1-9][0-9]{0,5})(KB|MB|GB|TB)$"
  peer_name_pattern         = "^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$"
  image_pattern             = "^[a-z0-9][a-z0-9._/:@-]{0,254}$"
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
  description = "OAuth token of the Clever Cloud account (clever login). The gateway steps sign their Clever Cloud API requests with it to create, read and remove the external peer of the Network Group."
  type        = string
  sensitive   = true
}

variable "clever_secret" {
  description = "OAuth secret paired with clever_token."
  type        = string
  sensitive   = true
}

variable "name" {
  description = "Prefix for the names of the cluster, the node group, the Network Group and the gateway peer of this installation."
  type        = string
  default     = "greycat"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name))
    error_message = "name is 2 to 21 lower-case letters, digits and hyphens, starting with a letter."
  }
}

variable "network_group" {
  description = "Private network that reaches GreyCat through the WireGuard gateway, an external peer of the group (a CKE cluster cannot join a Network Group). {} (default): the module creates <name>-network. { id = \"ng_...\" }: the gateway joins that existing group. null: no gateway; GreyCat is then reachable through kubectl port-forward only."
  type = object({
    id = optional(string)
  })
  default = {}

  validation {
    condition     = try(var.network_group.id, null) == null || can(regex("^ng_[0-9a-f-]+$", coalesce(try(var.network_group.id, null), "-")))
    error_message = "network_group.id is the ID of a Network Group: ng_..."
  }
}

# --- Code -------------------------------------------------------------------------------------------------------------

variable "code" {
  description = "This repository, deployed at one commit. repository: its https:// git address, from which the pod fetches commit. commit: a full commit hash you have read; the plan stops unless it is the commit of the module code that OpenTofu runs, and a branch or a tag of repository points to it. version: optional signed tag of this repository that must point to commit, checked against signers. authentication: read credentials, <account>:<token>, for a private repository; they go to a Kubernetes Secret read by the init container of the pod only."
  type = object({
    repository     = string
    commit         = string
    version        = optional(string)
    authentication = optional(string)
  })
  sensitive = true

  validation {
    condition     = can(regex(local.https_git_address_pattern, var.code.repository)) && !can(regex("^https://[^/]*@", var.code.repository))
    error_message = "code.repository is an https:// git address without credentials (no <account>@ before the host): the pod fetches the code from it, and read credentials go in code.authentication."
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
    error_message = "code.authentication is <account>:<token>: an account, and a read token of the repository."
  }
}

variable "signers" {
  description = "Keys allowed to sign code.version, in the allowed signers format of ssh-keygen: one line per key, such as <email> namespaces=\"git\" ssh-ed25519 AAAA... Required with code.version, unused without it."
  type        = string
  default     = null
}

variable "program" {
  description = "The GCL program that GreyCat runs: the folder of its project.gcl. folder alone: a folder of this repository, such as examples/hello. repository and commit: the program comes from that git repository (https://), at that full commit hash, and folder is a folder inside it (. for its root)."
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
    condition     = var.program.repository == null || (can(regex(local.https_git_address_pattern, coalesce(var.program.repository, "-"))) && !can(regex("^https://[^/]*@", coalesce(var.program.repository, "-"))))
    error_message = "program.repository is an https:// git address without credentials (no <account>@ before the host): the pod fetches the program from it, and read credentials go in program_authentication."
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
    error_message = "Without program.repository, program.folder is a folder of a program in this repository, such as examples/hello."
  }
}

variable "program_authentication" {
  description = "Read credentials for a private program repository, as <account>:<token>. They go to a Kubernetes Secret read by the init container of the pod only: use a read-only token of that repository alone."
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
    condition     = length(setintersection(keys(var.accounts), ["admin", "root", "warm_up"])) == 0
    error_message = "admin and root are accounts of the launcher and of GreyCat, and warm_up is refused: its password setting, GC_WARM_UP_PASSWORD, is reserved by the launcher."
  }
}

variable "admin_role" {
  description = "Role of the admin account, the account of the operator for the Explorer: a choice of the installation. A role of the program that grants only what the operator needs, such as a read role. admin grants every power."
  type        = string
  default     = "reader"

  validation {
    condition     = can(regex(local.role_pattern, var.admin_role))
    error_message = "admin_role is a role name: lower-case letters, digits and underscores."
  }
}

variable "start_check" {
  description = "Optional function of the program, such as module::function, that returns \"registrations: complete\" once main has registered everything. The launcher stops the start, before any account is set, if it does not say so in time."
  type        = string
  default     = null

  validation {
    condition     = var.start_check == null || can(regex("^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*){1,2}$", coalesce(var.start_check, "-")))
    error_message = "start_check is the name of a function, such as module::function."
  }
}

# The prefixes of the launcher, of its lock, of GreyCat, of the platform and of the modules: no setting of the program
# uses them, and the program declares none of them to the launcher.
locals {
  reserved_prefixes = ["GC_", "GREYCAT_", "PROJECT_", "LOCK_", "CC_", "INSTANCE_", "APP_", "KUBERNETES_", "CODE_", "PROGRAM_", "SCENARIO_", "BACKUP_", "RESTIC_", "CELLAR_"]
}

variable "launcher" {
  description = "What else the program declares to the launcher (deploy/launcher). prefixes: the prefixes of the settings of the program, such as SENSORS_. settings: the names declared under them. ceilings: whole numbers, 0 included. ranges: NAME:lowest:highest. build_hook: a script of the program folder that the build runs before the GCL tests. checksums_file: a file of the program folder with the SHA-256 checksums of the GreyCat archives. files_on_store: true puts the files/ folder of GreyCat on the volume. warm_up: a function called once the accounts are set, with arguments, as account, for each line of file."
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
    error_message = "launcher.prefixes are prefixes such as SENSORS_ (upper-case letters and digits, then _), none of the launcher, its lock, GreyCat, the platform or the modules."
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

variable "greycat_cache" {
  description = "Cache of GreyCat (GC_CACHE), such as 1GB. It stays under greycat_memory_limit."
  type        = string
  default     = "1GB"
  nullable    = false

  validation {
    condition     = can(regex(local.cache_pattern, var.greycat_cache))
    error_message = "greycat_cache is a size such as 1GB: a number, then KB, MB, GB or TB."
  }
}

variable "greycat_settings" {
  description = "Further settings of the launcher and of GreyCat, as GC_* and GREYCAT_* environment variables, such as GREYCAT_REQUEST_TTL or GC_STORE_SIZE. Refused here: the store, the cache and the passwords, which the module sets; the admin role, set through admin_role; the port; and the test settings."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for k in keys(var.greycat_settings) : can(regex("^(GC|GREYCAT)_[A-Z0-9_]+$", k))])
    error_message = "greycat_settings keys are GC_* or GREYCAT_* environment variable names."
  }
  validation {
    condition     = alltrue([for k in keys(var.greycat_settings) : !contains(["GC_STORE_DIR", "GC_CACHE", "GC_PORT", "GC_ADMIN_ROLE"], k) && !endswith(k, "_PASSWORD")])
    error_message = "greycat_settings cannot set GC_STORE_DIR, GC_CACHE or a password, which the module sets, GC_ADMIN_ROLE, set through admin_role, nor GC_PORT, which the Service and the gateway expect at 8080."
  }
  validation {
    condition     = alltrue([for k in keys(var.greycat_settings) : !can(regex(local.test_setting_pattern, k))])
    error_message = "greycat_settings cannot set a test setting (*_TEST*): they serve local tests only."
  }
  validation {
    condition     = startswith(lookup(var.greycat_settings, "GC_RESTORE_URL", "file://"), "file://")
    error_message = "greycat_settings.GC_RESTORE_URL is a file:// address: greycat_settings is not a secret, and goes to the pod as it is, so a signed link never goes in it."
  }
}

variable "program_settings" {
  description = "Environment variables that the program reads. Their names use none of the prefixes of the launcher, of its lock, of GreyCat, of the platform or of the modules, and no test setting (*_TEST*). Under a prefix of launcher.prefixes, the launcher refuses a name that launcher does not declare."
  type        = map(string)
  default     = { SENSORS_VALUE_MAX = "1000" }

  validation {
    condition = alltrue([
      for k in keys(var.program_settings) : can(regex("^[A-Z][A-Z0-9_]*$", k)) && !anytrue([for p in local.reserved_prefixes : startswith(k, p)])
    ])
    error_message = "program_settings keys are upper-case environment variable names without a prefix of the launcher, its lock, GreyCat, the platform or the modules."
  }
  validation {
    condition     = alltrue([for k in keys(var.program_settings) : !can(regex(local.test_setting_pattern, k))])
    error_message = "program_settings cannot set a test setting (*_TEST*): they serve local tests only."
  }
}

# --- Cluster ----------------------------------------------------------------------------------------------------------

variable "cluster" {
  description = "The CKE cluster. {} (default): the module creates <name>-k8s, with persistent storage. { id, kubeconfig }: the module deploys into that existing cluster, with that kubeconfig, which must reach it as an administrator; the cluster then needs persistent storage already."
  type = object({
    id         = optional(string)
    kubeconfig = optional(string)
  })
  default   = {}
  sensitive = true

  validation {
    condition     = (var.cluster.id == null) == (var.cluster.kubeconfig == null)
    error_message = "cluster.id and cluster.kubeconfig go together: both to reuse a cluster, neither to create one."
  }
  validation {
    condition     = var.cluster.id == null || can(regex("^kubernetes_[0-9A-Za-z]+$", coalesce(var.cluster.id, "-")))
    error_message = "cluster.id is the ID of a CKE cluster: kubernetes_..."
  }
}

variable "cluster_version" {
  description = "Kubernetes version of a cluster that the module creates, MAJOR.MINOR such as 1.37. Null: the platform default. The provider checks it at plan; a change moves the cluster in place."
  type        = string
  default     = null

  validation {
    condition     = var.cluster_version == null || can(regex("^1\\.[0-9]{1,3}$", coalesce(var.cluster_version, "-")))
    error_message = "cluster_version is MAJOR.MINOR, such as 1.37."
  }
}

variable "cluster_topology" {
  description = "Control plane of a cluster that the module creates. ALL_IN_ONE (default, one XL machine): the control plane and GreyCat share the same machines. DEDICATED_COMPUTE: workloads run on node_group, which is then required. A change replaces the cluster and deletes its volumes: force_destroy_data guards it."
  type = object({
    type               = string
    flavor             = string
    replication_factor = optional(number, 1)
  })
  default = {
    type   = "ALL_IN_ONE"
    flavor = "XL"
  }

  validation {
    condition     = contains(["ALL_IN_ONE", "DEDICATED_COMPUTE"], var.cluster_topology.type)
    error_message = "cluster_topology.type is ALL_IN_ONE or DEDICATED_COMPUTE."
  }
  validation {
    condition     = can(regex(local.flavor_pattern, var.cluster_topology.flavor))
    error_message = "cluster_topology.flavor is a Clever Cloud instance size, such as S, M, L or XL."
  }
  validation {
    condition     = var.cluster_topology.replication_factor >= 1 && var.cluster_topology.replication_factor <= 5 && floor(var.cluster_topology.replication_factor) == var.cluster_topology.replication_factor
    error_message = "cluster_topology.replication_factor is a whole number from 1 to 5."
  }
}

variable "node_group" {
  description = "Node group of the cluster, <name>-nodes: flavor and number of nodes. Null (default): none, GreyCat runs on the machines of an ALL_IN_ONE control plane. The organisation quota counts the control plane and the nodes together. With a node group, GreyCat and the gateway avoid the control plane nodes."
  type = object({
    flavor = string
    size   = number
  })
  default = null

  validation {
    condition     = var.node_group == null || can(regex(local.flavor_pattern, try(var.node_group.flavor, "-")))
    error_message = "node_group.flavor is a Clever Cloud instance size, such as S, M, L or XL."
  }
  validation {
    condition     = var.node_group == null || try(var.node_group.size >= 1 && var.node_group.size <= 10 && floor(var.node_group.size) == var.node_group.size, false)
    error_message = "node_group.size is a whole number of nodes from 1 to 10."
  }
}

variable "namespace" {
  description = "Kubernetes namespace of GreyCat and of the gateway."
  type        = string
  default     = "greycat"

  validation {
    condition     = can(regex(local.kubernetes_name_pattern, var.namespace)) && !contains(["default", "kube-system", "kube-public", "kube-node-lease"], var.namespace)
    error_message = "namespace is a Kubernetes namespace name of its own: lower-case letters, digits and hyphens, not one of the cluster."
  }
}

variable "greycat_cpu" {
  description = "CPU requested by the GreyCat pod, such as 2 or 500m. No CPU limit: GreyCat may use what the node leaves free."
  type        = string
  default     = "2"
  nullable    = false

  validation {
    condition     = can(regex("^([1-9][0-9]{0,2}|[1-9][0-9]{0,5}m)$", var.greycat_cpu))
    error_message = "greycat_cpu is a CPU quantity, such as 2 or 500m."
  }
}

variable "greycat_memory_request" {
  description = "Memory requested by the GreyCat pod, such as 4Gi."
  type        = string
  default     = "4Gi"
  nullable    = false

  validation {
    condition     = can(regex(local.memory_pattern, var.greycat_memory_request))
    error_message = "greycat_memory_request is a memory quantity such as 4Gi or 512Mi."
  }
}

variable "greycat_memory_limit" {
  description = "Memory limit of the GreyCat pod, such as 6Gi: the build, the GCL tests and GreyCat itself run under it. greycat_cache stays under it."
  type        = string
  default     = "6Gi"
  nullable    = false

  validation {
    condition     = can(regex(local.memory_pattern, var.greycat_memory_limit))
    error_message = "greycat_memory_limit is a memory quantity such as 6Gi or 512Mi."
  }
}

variable "volume_size" {
  description = "Size of the volume of the store, such as 20Gi. It can grow, never shrink: a smaller size stops the apply before any object is changed."
  type        = string
  default     = "20Gi"
  nullable    = false

  validation {
    condition     = can(regex("^[1-9][0-9]{0,4}Gi$", var.volume_size))
    error_message = "volume_size is a whole number of Gi, such as 20Gi."
  }
}

variable "storage_class" {
  description = "Storage class of the volume, read at its creation only: a later change is not applied to an existing volume. Null (default): the default class of the cluster (Ceph RBD, formatted ext4). The launcher accepts a local file system only (ext4, xfs...): never a shared file system such as CephFS."
  type        = string
  default     = null

  validation {
    condition     = var.storage_class == null || can(regex("^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$", coalesce(var.storage_class, "-")))
    error_message = "storage_class is the name of a Kubernetes storage class."
  }
}

variable "greycat_start_seconds" {
  description = "Longest wait, in seconds, for GreyCat to be ready after an apply that changes its pod: the pod installs its packages and GreyCat, runs the GCL tests, then starts. Past it, the apply fails with the last lines of the pod logs. Not waited for while greycat_settings sets GC_MAINTENANCE."
  type        = number
  default     = 3600

  validation {
    condition     = var.greycat_start_seconds >= 60 && var.greycat_start_seconds <= 21600 && floor(var.greycat_start_seconds) == var.greycat_start_seconds
    error_message = "greycat_start_seconds is a whole number of seconds from 60 to 21600."
  }
}

variable "late_members" {
  description = "IDs of the members of network_group that the same apply creates after the gateway, such as an application that reaches GreyCat through greycat_private_url (a root module cannot create it earlier: it needs that address). The gateway configuration is synced again once they exist, so that it knows them. Without them, the one sync of each apply comes first."
  type        = list(string)
  default     = []
}

variable "gateway" {
  description = "WireGuard gateway, the external peer of network_group that forwards port 8080 to GreyCat. port: its UDP listen port, from 50000 to 50999, the only range that the platform does not throttle. mtu: the MTU inside the tunnel. peer_name: its label in the group, <name>-gateway by default, unique in the group."
  type = object({
    port      = optional(number, 50500)
    mtu       = optional(number, 1280)
    peer_name = optional(string)
  })
  default = {}

  validation {
    condition     = var.gateway.port >= 50000 && var.gateway.port <= 50999 && floor(var.gateway.port) == var.gateway.port
    error_message = "gateway.port is a whole number from 50000 to 50999: outside it, the platform caps the tunnel's UDP at 1,000 packets per second."
  }
  validation {
    condition     = var.gateway.mtu >= 576 && var.gateway.mtu <= 9000 && floor(var.gateway.mtu) == var.gateway.mtu
    error_message = "gateway.mtu is a whole number from 576 to 9000."
  }
  validation {
    condition     = var.gateway.peer_name == null || can(regex(local.peer_name_pattern, coalesce(var.gateway.peer_name, "-")))
    error_message = "gateway.peer_name is 1 to 63 letters, digits, dots, underscores and hyphens, starting with a letter or a digit."
  }
}

variable "base_image" {
  description = "Container image of the GreyCat pod and of the gateway: a Debian release, on which the pods install what they need at each start."
  type        = string
  default     = "debian:trixie-slim"

  validation {
    condition     = can(regex(local.image_pattern, var.base_image))
    error_message = "base_image is a container image reference, such as debian:trixie-slim."
  }
}

# --- Data -------------------------------------------------------------------------------------------------------------

variable "force_destroy_data" {
  description = "Allows destroy, a change of namespace, or a replacement of the cluster, to delete the volume of the store and its archives. Set it to true and run apply first."
  type        = bool
  default     = false
}

# --- The state of this configuration ----------------------------------------------------------------------------------

variable "state_passphrase" {
  description = "Passphrase that encrypts the state and plan files, 16 characters or more, passed as TF_VAR_state_passphrase. It cannot be recovered."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.state_passphrase) >= 16
    error_message = "state_passphrase is 16 characters or more."
  }
}
