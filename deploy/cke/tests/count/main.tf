# An example root in miniature: the module behind count, as the example roots use it (target = linux or cke). It has
# no provider block, and neither has the module: tests/cke.tftest.hcl gives simulated providers.

terraform {
  required_providers {
    clevercloud = {
      source = "CleverCloud/clevercloud"
    }
    random = {
      source = "hashicorp/random"
    }
    external = {
      source = "hashicorp/external"
    }
  }
}

variable "target" {
  type = string
}

variable "organisation" {
  type = string
}

variable "clever_token" {
  type      = string
  sensitive = true
}

variable "clever_secret" {
  type      = string
  sensitive = true
}

variable "code" {
  type = object({
    repository = string
    commit     = string
  })
  sensitive = true
}

variable "program" {
  type = object({
    folder = string
  })
}

variable "accounts" {
  type = map(string)
}

variable "admin_role" {
  type = string
}

module "cke" {
  count         = var.target == "cke" ? 1 : 0
  source        = "../.."
  organisation  = var.organisation
  clever_token  = var.clever_token
  clever_secret = var.clever_secret
  code          = var.code
  program       = var.program
  accounts      = var.accounts
  admin_role    = var.admin_role
}

output "cluster_ids" {
  value = module.cke[*].cluster_id
}
