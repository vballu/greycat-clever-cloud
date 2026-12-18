# What an apply does to the state of an installation made by a version of this module with a WireGuard gateway (an
# external peer of a Network Group) or with secrets in the input of its steps (README.md, Upgrade). Members reach
# GreyCat through the Network Group of the cluster (main.tf).
#
# These resources kept secrets in input, which OpenTofu copies to output and shows in clear in a plan that removes them.
# They leave the state without a step of theirs: forgetting runs no provisioner, so neither the gateway removal with
# the credentials kept there nor the deletion of the namespace runs. The README tells how to drop them from the state
# before the apply, so that no plan shows them.
removed {
  from = terraform_data.gateway_peer

  lifecycle {
    destroy = false
  }
}

# Replaced by namespace_deletion (kubernetes.tf), which keeps its kubeconfig as a secret. Forgotten, never destroyed:
# its destroy step would delete the namespace and the volume.
removed {
  from = terraform_data.namespace

  lifecycle {
    destroy = false
  }
}

# The group <name>-network that the module created for the gateway: left in place and dropped from the state. Other
# applications may still be linked to it; the operator deletes it once they have joined the group of the cluster.
removed {
  from = module.network_group

  lifecycle {
    destroy = false
  }
}

# Removes a WireGuard gateway, once, with the current credentials and kubeconfig, which reach the step through its
# environment and never the state: the external peer <name>-gateway and its parent member from every Network Group of
# the organisation, then the Deployment and the Secret gateway-wireguard of the namespace. Finds nothing on an
# installation that never had a gateway.
resource "terraform_data" "gateway_removal" {
  input = { peer = "${var.name}-gateway", namespace = var.namespace }

  depends_on = [terraform_data.objects]

  provisioner "local-exec" {
    command = "python3 \"$SCRIPT\" gateway-cleanup"
    environment = {
      SCRIPT             = local.cke
      CLEVER_TOKEN       = var.clever_token
      CLEVER_SECRET      = var.clever_secret
      ORGANISATION       = var.organisation
      PEER_NAME          = "${var.name}-gateway"
      NAMESPACE          = var.namespace
      KUBECONFIG_CONTENT = local.kubeconfig
    }
  }
}
