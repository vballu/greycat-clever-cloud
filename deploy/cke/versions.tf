terraform {
  required_version = ">= 1.10.0"

  # No provider block here: the example roots configure the providers, so that the module can take count.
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
