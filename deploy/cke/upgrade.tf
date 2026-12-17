# What an apply does to the state of an installation that holds a WireGuard gateway, an external peer of a Network
# Group (README.md, Upgrade). Members reach GreyCat through the Network Group of the cluster (main.tf).

# The external peer of the gateway, its parent member, and the Deployment and Secret gateway-wireguard: removed by the
# step that the resource held, with the values kept in the state (the group, the peer name, the namespace, the
# kubeconfig and the Clever Cloud credentials). Nothing of the gateway stays in its group or in the cluster.
removed {
  from = terraform_data.gateway_peer

  lifecycle {
    destroy = true
  }

  provisioner "local-exec" {
    when    = destroy
    command = "python3 \"$SCRIPT\" gateway-remove"
    environment = {
      SCRIPT             = self.input.SCRIPT
      CLEVER_TOKEN       = self.input.CLEVER_TOKEN
      CLEVER_SECRET      = self.input.CLEVER_SECRET
      ORGANISATION       = self.input.ORGANISATION
      NETWORK_GROUP      = self.input.NETWORK_GROUP
      PEER_NAME          = self.input.PEER_NAME
      NAMESPACE          = self.input.NAMESPACE
      KUBECONFIG_CONTENT = self.input.KUBECONFIG_CONTENT
    }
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
