output "greycat_url" {
  value = module.greycat.greycat_url
}

output "greycat_private_url" {
  value = module.greycat.greycat_private_url
}

output "admin_password" {
  value     = module.greycat.admin_password
  sensitive = true
}

output "account_passwords" {
  value     = module.greycat.account_passwords
  sensitive = true
}

output "network_group" {
  value = module.greycat.network_group
}

output "code" {
  value = module.greycat.code
}

output "program" {
  value = module.greycat.program
}

output "greycat_settings" {
  value = module.greycat.greycat_settings
}

output "sizing" {
  value = module.greycat.sizing
}

output "name" {
  value = module.greycat.name
}

output "organisation" {
  value = module.greycat.organisation
}

output "cluster_id" {
  value = module.greycat.cluster_id
}

output "kubeconfig" {
  value     = module.greycat.kubeconfig
  sensitive = true
}

output "port_forward_command" {
  value = module.greycat.port_forward_command
}

output "gateway_peer_id" {
  value = module.greycat.gateway_peer_id
}
