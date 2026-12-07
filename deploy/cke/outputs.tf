output "greycat_url" {
  description = "Public address of GreyCat: always null on CKE, which offers no public access (README.md, known limits)."
  value       = null
}

output "greycat_private_url" {
  description = "Address of GreyCat inside the Network Group, through the WireGuard gateway, or null without one. It answers members of the group only; an external peer has no DNS name, so this is an IP address, which changes if the peer is created again."
  value       = try(data.external.gateway[0].result.ip, "") == "" ? null : "http://${data.external.gateway[0].result.ip}:8080"
}

output "admin_password" {
  description = "Password of the admin account of GreyCat, for the Explorer. Read it with: tofu output -raw admin_password"
  value       = random_password.admin.result
  sensitive   = true
}

output "account_passwords" {
  description = "Password of each account of the program, by account name. Read one with: tofu output -json account_passwords | jq -r .<account>"
  value       = { for a, _ in var.accounts : a => random_password.account[a].result }
  sensitive   = true
}

output "network_group" {
  description = "ID of the Network Group that the gateway joins, or null without one."
  value       = local.network_group_id
}

output "code" {
  description = "This repository and the commit that the pod runs, after the checks of the plan."
  value       = { repository = local.code_repository, commit = local.code_commit }
}

output "program" {
  description = "The program deployed: its repository and commit, or this repository at the commit deployed, and its folder."
  value = {
    repository = coalesce(var.program.repository, local.code_repository)
    commit     = coalesce(var.program.commit, local.code_commit)
    folder     = var.program.folder
  }
}

output "greycat_settings" {
  description = "The settings of greycat_settings as the environment of the GreyCat container holds them, for a root module to check what reaches GreyCat."
  value       = tomap({ for k, v in local.greycat_environment : k => v if contains(keys(var.greycat_settings), k) })
}

output "sizing" {
  description = "The resources of the GreyCat container, its cache and the size of its volume, as the manifest gives them: { cpu, memory_request, memory_limit, cache, volume_size }, for a root module to check what reaches the cluster."
  value = {
    cpu            = local.greycat_resources.requests.cpu
    memory_request = local.greycat_resources.requests.memory
    memory_limit   = local.greycat_resources.limits.memory
    cache          = local.greycat_environment["GC_CACHE"]
    volume_size    = local.volume_size
  }
}

output "name" {
  description = "Prefix of the names of this installation."
  value       = var.name
}

output "organisation" {
  description = "ID of the Clever Cloud organisation of this installation."
  value       = var.organisation
}

output "cluster_id" {
  description = "ID of the CKE cluster."
  value       = local.cluster_id
}

output "kubeconfig" {
  description = "Administrator kubeconfig of the cluster. Write it to a file of mode 0600, never to a repository: umask 077; tofu output -raw kubeconfig > kubeconfig"
  value       = local.kubeconfig
  sensitive   = true
}

output "port_forward_command" {
  description = "Reaches GreyCat from this machine, at http://127.0.0.1:18080, with the kubeconfig above."
  value       = "kubectl --kubeconfig kubeconfig -n ${var.namespace} port-forward svc/greycat 18080:8080"
}

output "gateway_peer_id" {
  description = "ID of the gateway peer in the Network Group, or null without one."
  value       = try(data.external.gateway[0].result.id, "") == "" ? null : data.external.gateway[0].result.id
}
