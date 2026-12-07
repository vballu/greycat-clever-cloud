terraform {
  required_version = ">= 1.10.0"

  required_providers {
    clevercloud = {
      source  = "CleverCloud/clevercloud"
      version = "~> 3.1"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
    external = {
      source  = "hashicorp/external"
      version = "~> 2.3"
    }
  }
}
