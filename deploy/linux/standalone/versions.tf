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

  # The state holds every secret of the installation: it is always encrypted, with a key derived from
  # var.state_passphrase. Losing the passphrase means losing the state. One installation, one state, one passphrase:
  # the state of one installation never opens another.
  encryption {
    key_provider "pbkdf2" "state" {
      passphrase = var.state_passphrase
    }
    method "aes_gcm" "state" {
      keys = key_provider.pbkdf2.state
    }
    state {
      method   = method.aes_gcm.state
      enforced = true
    }
    plan {
      method   = method.aes_gcm.state
      enforced = true
    }
  }
}

provider "clevercloud" {
  organisation = var.organisation
  token        = var.clever_token
  secret       = var.clever_secret
}
