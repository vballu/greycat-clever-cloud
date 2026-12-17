# The settings of this example. The modules check every value: deploy/linux/variables.tf and
# deploy/cke/variables.tf describe each of them.

variable "target" {
  description = "Where GreyCat runs: linux (a Clever Cloud Linux application) or cke (a pod on Clever Kubernetes Engine)."
  type        = string

  validation {
    condition     = contains(["linux", "cke"], var.target)
    error_message = "target is linux or cke."
  }
}

variable "organisation" {
  description = "ID of the Clever Cloud organisation that holds every resource: orga_..., or user_... for a personal space."
  type        = string
}

variable "name" {
  description = "Prefix for the names of the resources of this installation."
  type        = string
  default     = "hello"
}

variable "region" {
  description = "Clever Cloud region (linux)."
  type        = string
  default     = "par"
}

variable "code" {
  description = "This repository, at the commit that is deployed: repository (target linux: https://, or file:// for a local clone; target cke: https:// only, as the pod fetches it), commit (40 hexadecimal characters, the tip of a branch or a tag of repository), optionally version (a signed tag that points to commit, checked against signers) and authentication (<account>:<token> for a private repository, best passed in TF_VAR_code)."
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

variable "greycat_flavor" {
  description = "Instance size of the GreyCat application (linux)."
  type        = string
  default     = "S"
}

variable "greycat_cache" {
  description = "Cache of GreyCat (GC_CACHE), such as 1GB, on both targets. On cke, it stays under greycat_memory_limit."
  type        = string
  default     = "1GB"
}

variable "greycat_cpu" {
  description = "CPU requested by the GreyCat pod, such as 6 (cke only). Null (default): the default of deploy/cke, which checks the value."
  type        = string
  default     = null
}

variable "greycat_memory_request" {
  description = "Memory requested by the GreyCat pod, such as 24Gi (cke only). Null (default): the default of deploy/cke, which checks the value."
  type        = string
  default     = null
}

variable "greycat_memory_limit" {
  description = "Memory limit of the GreyCat pod, such as 28Gi, above greycat_cache (cke only). Null (default): the default of deploy/cke, which checks the value."
  type        = string
  default     = null
}

variable "volume_size" {
  description = "Size of the volume of the store, such as 200Gi; it can grow, never shrink (cke only). Null (default): the default of deploy/cke, which checks the value."
  type        = string
  default     = null
}

variable "greycat_settings" {
  description = "Further GC_* and GREYCAT_* settings of GreyCat and its launcher, such as GREYCAT_REQUEST_TTL, on both targets. The module checks them: deploy/linux/variables.tf and deploy/cke/variables.tf list those it refuses."
  type        = map(string)
  default     = {}
}

variable "cluster" {
  description = "CKE cluster (cke): {} creates one for this installation; { id, kubeconfig } reuses an existing one."
  type = object({
    id         = optional(string)
    kubeconfig = optional(string)
  })
  default   = {}
  sensitive = true
}

variable "cluster_topology" {
  description = "Size of the CKE cluster that the module creates (cke): ALL_IN_ONE runs GreyCat on the machines of the control plane."
  type = object({
    type               = string
    flavor             = string
    replication_factor = optional(number, 1)
  })
  default = {
    type   = "ALL_IN_ONE"
    flavor = "XL"
  }
}

variable "node_port" {
  description = "Port of GreyCat on the node of the CKE cluster (cke), from 30000 to 32767: members of the Network Group of the cluster reach it at greycat_private_url. Null: no NodePort, GreyCat through kubectl port-forward only; the way for a cluster of several nodes (a replication_factor above 1, or a cluster given in cluster with more nodes), where deploy/cke refuses a NodePort."
  type        = number
  default     = 30880
}

variable "force_destroy_data" {
  description = "Allows destroy to delete the stored data (FS Bucket on linux, volume on cke). Set it to true and run apply before destroy."
  type        = bool
  default     = false
}

# --- Backups (linux) ----------------------------------------------------------------------------------------------

variable "backup" {
  description = "Scheduled backups of the store (linux only), off when null (default): the backup variable of deploy/linux, with every field of its type, which that module checks. repository: your own S3 bucket in place of the Cellar add-on of the module, with its keys in backup_repository_key_id and backup_repository_key_secret."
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
    condition     = var.backup == null || var.target == "linux"
    error_message = "backup is for target = linux: the backup application is part of deploy/linux."
  }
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
