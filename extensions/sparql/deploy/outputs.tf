output "program" {
  description = "The declaration of the triple store for deploy/linux: folder, accounts, admin_role, start_check, launcher and program_settings, each the variable of the same name there. Computed from the variables of this module and hooks/project.sh alone."
  value       = local.program
}

output "sparql_endpoint" {
  description = "SPARQL endpoint of the bridge, the embedded Oxigraph architecture. The GreyCat-native architecture answers at /greycat/sparql."
  value       = "${local.bridge_url}/sparql"
}

output "bridge_url" {
  description = "Address of the bridge, for the clients and scripts/smoke_test.sh."
  value       = local.bridge_url
}

output "bridge_private_url" {
  description = "Address of the bridge inside the Network Group, http://app-<ID>.m.ng-<ID>.cc-ng.cloud and the port of the platform, without a final slash. It resolves from a member of the group only."
  value       = local.bridge_private_url
}

output "reader_username" {
  description = "Client account of the bridge that reads."
  value       = var.reader_username
}

output "reader_password" {
  description = "Password of the reading client account. Read it with: tofu output -raw reader_password"
  value       = random_password.sparql_reader.result
  sensitive   = true
}

output "writer_username" {
  description = "Client account of the bridge that writes, or null when writes are off."
  value       = var.writer_username
}

output "writer_password" {
  description = "Password of the writing client account, or null. Read it with: tofu output -raw writer_password"
  value       = local.writes ? random_password.sparql_writer[0].result : null
  sensitive   = true
}

output "applications" {
  description = "IDs of the applications, for clever logs and clever ssh: bridge, and automate when it exists."
  value = merge(
    { bridge = clevercloud_rust.bridge.id },
    local.automate_on ? { automate = clevercloud_linux.automate[0].id } : {},
  )
}
