output "sparql_endpoint" {
  description = "Public SPARQL endpoint of the embedded architecture. The GreyCat-native architecture answers at /greycat/sparql."
  value       = module.sparql.sparql_endpoint
}

output "bridge_url" {
  description = "Public address of the bridge."
  value       = module.sparql.bridge_url
}

# Marked sensitive: once benchmark is set, the reader password is part of the automation application, and OpenTofu
# marks every value derived from it. Read it with: tofu output -raw bridge_private_url
output "bridge_private_url" {
  description = "Address of the bridge inside the Network Group: the value of benchmark.bridge_url."
  value       = module.sparql.bridge_private_url
  sensitive   = true
}

output "reader_username" {
  value = module.sparql.reader_username
}

output "reader_password" {
  description = "Password of the reader account: tofu output -raw reader_password"
  value       = module.sparql.reader_password
  sensitive   = true
}

output "writer_username" {
  description = "Client account of the bridge that writes, or null when writes are off."
  value       = module.sparql.writer_username
}

output "writer_password" {
  description = "Password of the writer account of the bridge, or null when writes are off: tofu output -raw writer_password"
  value       = module.sparql.writer_password
  sensitive   = true
}

output "greycat_url" {
  description = "Public address of GreyCat with public_domain, or null. The Explorer is at <address>/explorer/."
  value       = module.linux.greycat_url
}

output "greycat_private_url" {
  value = module.linux.greycat_private_url
}

output "admin_password" {
  description = "Password of the admin account of GreyCat, for the Explorer: tofu output -raw admin_password"
  value       = module.linux.admin_password
  sensitive   = true
}

output "account_passwords" {
  description = "Password of each account of the triple store in GreyCat, editor included when editor is true: tofu output -json account_passwords"
  value       = module.linux.account_passwords
  sensitive   = true
}

output "code" {
  description = "Repository and commit deployed."
  value       = module.linux.code
  sensitive   = true
}

output "program" {
  description = "The program deployed: this repository at the commit deployed, and the folder of the engine."
  value       = module.linux.program
}

output "restic_password" {
  description = "Key of the restic repository of the backups, or null without backup: tofu output -raw restic_password. Keep it in a password manager."
  value       = module.linux.restic_password
  sensitive   = true
}

output "restic_repository" {
  description = "Address of the restic repository of the backups, for restic -r, or null without backup."
  value       = module.linux.restic_repository
}

output "applications" {
  description = "IDs of the applications, for clever logs and clever ssh."
  value       = merge(module.linux.applications, module.sparql.applications)
  sensitive   = true
}

output "network_group" {
  value = module.linux.network_group
}
