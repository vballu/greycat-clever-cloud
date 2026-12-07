locals {
  greycat = var.target == "linux" ? module.linux[0] : module.cke[0]
}

output "greycat_url" {
  description = "Public address of GreyCat (linux with public_domain), or null."
  value       = var.target == "linux" ? module.linux[0].greycat_url : null
}

output "greycat_private_url" {
  description = "Address of GreyCat inside its Network Group."
  value       = local.greycat.greycat_private_url
}

output "admin_password" {
  value     = local.greycat.admin_password
  sensitive = true
}

output "account_passwords" {
  description = "Password of each account of the program: tofu output -json account_passwords"
  value       = local.greycat.account_passwords
  sensitive   = true
}

output "network_group" {
  value = local.greycat.network_group
}

output "code" {
  description = "Repository and commit deployed."
  value       = local.greycat.code
  sensitive   = true
}

output "port_forward_command" {
  description = "Command that opens GreyCat at http://127.0.0.1:18080 (cke) with the kubeconfig output written to ./kubeconfig, or null."
  value       = var.target == "cke" ? module.cke[0].port_forward_command : null
}

output "kubeconfig" {
  description = "Kubeconfig of the cluster (cke), or null: umask 077; tofu output -raw kubeconfig > kubeconfig"
  value       = var.target == "cke" ? module.cke[0].kubeconfig : null
  sensitive   = true
}

output "loader_application" {
  description = "ID of the loader application (loader), for its logs: clever logs --app <ID>. Null without loader."
  value       = var.loader == null ? null : clevercloud_linux.loader[0].id
}

output "restic_password" {
  description = "Key of the restic repository of the backups (linux with backup), or null: tofu output -raw restic_password. Keep it in a password manager."
  value       = var.target == "linux" ? module.linux[0].restic_password : null
  sensitive   = true
}

output "restic_repository" {
  description = "Address of the restic repository of the backups, for restic -r (linux with backup), or null."
  value       = var.target == "linux" ? module.linux[0].restic_repository : null
}

output "applications" {
  description = "IDs of the applications, for clever logs and clever ssh (linux): greycat, and backup with backups; null on cke."
  value       = var.target == "linux" ? module.linux[0].applications : null
}
