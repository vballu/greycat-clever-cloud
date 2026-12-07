# The Network Group of one installation, on its own so that tests/network_group.tftest.hcl can plan a change of its
# description against an existing group.
#
# The provider (clevercloud 3.1.0) changes nothing of a Network Group in place: an update ends in "update not
# supported", and its plan marks the ID and the network of the group as unknown, which also plans an update of the
# application that joins it. The description is therefore kept as the group was created: a later change of the text
# below plans nothing and never stops an apply. A change of name still fails, before the application is changed.

terraform {
  required_providers {
    clevercloud = {
      source = "CleverCloud/clevercloud"
    }
  }
}

variable "name" {
  description = "Name of the Network Group."
  type        = string
}

variable "description" {
  description = "Description of the Network Group, set at creation only."
  type        = string
}

resource "clevercloud_networkgroup" "this" {
  name        = var.name
  description = var.description

  lifecycle {
    ignore_changes = [description]
  }
}

output "id" {
  description = "ID of the Network Group."
  value       = clevercloud_networkgroup.this.id
}

output "name" {
  description = "Name of the Network Group."
  value       = clevercloud_networkgroup.this.name
}

output "description" {
  description = "Description of the Network Group, as it was created."
  value       = clevercloud_networkgroup.this.description
}
