terraform {
  required_version = ">= 1.10.0"

  # No provider block: the root module that calls this one configures the providers.
  required_providers {
    clevercloud = {
      source  = "CleverCloud/clevercloud"
      version = "~> 3.1"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
}
