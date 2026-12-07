# The WireGuard gateway (k8s/gateway.yaml) and its configuration, set by scripts/gateway_wireguard.sh. The provider has
# no resource for an external peer of a Network Group: the script creates it through the Clever Cloud API
# (scripts/cke.py). Its private key is generated on this machine and kept in the Secret gateway-wireguard of the
# cluster only, never in the state.
#
# The configuration of a peer lists the other peers of the group as they are now: a member that restarts changes its
# key and address. Each apply therefore runs the script again (gateway_sync), which restarts the gateway when the
# configuration changed.

locals {
  gateway_script = "${path.module}/scripts/gateway_wireguard.sh"
  gateway_environment = {
    SCRIPT               = local.gateway_script
    CLEVER_TOKEN         = var.clever_token
    CLEVER_SECRET        = var.clever_secret
    GATEWAY_ORGANISATION = var.organisation
    GATEWAY_NETWORK      = local.network_group_id
    GATEWAY_PEER         = local.peer_name
    GATEWAY_NAMESPACE    = var.namespace
    GATEWAY_PORT         = tostring(var.gateway.port)
    GATEWAY_MTU          = tostring(var.gateway.mtu)
    KUBECONFIG_CONTENT   = local.kubeconfig
  }
}

# Removes the peer, its parent member and the gateway objects on destroy, or when the group, the peer name, the
# namespace or the cluster changes. Creation is left to gateway_sync, which creates a missing peer.
resource "terraform_data" "gateway_peer" {
  count            = var.network_group == null ? 0 : 1
  triggers_replace = [local.cluster_id, local.network_group_id, local.peer_name, var.namespace]
  input = {
    SCRIPT             = local.cke
    CLEVER_TOKEN       = var.clever_token
    CLEVER_SECRET      = var.clever_secret
    ORGANISATION       = var.organisation
    NETWORK_GROUP      = local.network_group_id
    PEER_NAME          = local.peer_name
    NAMESPACE          = var.namespace
    KUBECONFIG_CONTENT = local.kubeconfig
  }

  depends_on = [terraform_data.objects]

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

# Creates the peer when it is missing (or when its key is lost), writes its configuration, with the private key, the
# listen port and the MTU, to the Secret gateway-wireguard, and restarts the gateway when it changed. Runs at every
# apply.
resource "terraform_data" "gateway_sync" {
  count            = var.network_group == null ? 0 : 1
  triggers_replace = [timestamp()]

  depends_on = [terraform_data.gateway_peer]

  provisioner "local-exec" {
    command     = "bash \"$SCRIPT\""
    environment = local.gateway_environment
  }
}

# Runs the script again once the late members exist (late_members): a member that joins the group after the sync
# above is missing from the snapshot, and the gateway would never answer it. An application joins with its instance,
# after its deployment: the script first waits until each late member has a peer in the group, 600 s at most
# (LATE_MEMBERS of scripts/cke.py gateway-wait), and fails the apply past that. It changes nothing that the late members
# need (the address of the peer stays), so they do not wait for it.
resource "terraform_data" "gateway_resync" {
  count            = var.network_group == null || length(var.late_members) == 0 ? 0 : 1
  triggers_replace = [timestamp()]
  input            = var.late_members

  depends_on = [terraform_data.gateway_sync]

  provisioner "local-exec" {
    command     = "bash \"$SCRIPT\""
    environment = merge(local.gateway_environment, { LATE_MEMBERS = join(",", var.late_members) })
  }
}

# The peer ID and its address in the group, read once the sync is done: members of the group reach GreyCat there.
data "external" "gateway" {
  count   = var.network_group == null ? 0 : 1
  program = ["python3", local.cke, "gateway-address"]
  query = {
    clever_token  = var.clever_token
    clever_secret = var.clever_secret
    organisation  = var.organisation
    network_group = local.network_group_id
    peer_name     = local.peer_name
  }

  depends_on = [terraform_data.gateway_sync]
}
