output "oxigraph_url" {
  value = module.oxigraph.oxigraph_url
}

output "private_url" {
  value = module.oxigraph.private_url
}

output "username" {
  value = module.oxigraph.username
}

output "password" {
  value     = module.oxigraph.password
  sensitive = true
}

output "restic_password" {
  value     = module.oxigraph.restic_password
  sensitive = true
}

output "restic_repository" {
  value = module.oxigraph.restic_repository
}

output "oxigraph_application" {
  value = module.oxigraph.oxigraph_application
}

output "fsbucket" {
  value = module.oxigraph.fsbucket
}

output "network_group" {
  value = module.oxigraph.network_group
}

# --- Root configuration only ----------------------------------------------------------------------------------------

output "cellar_bucket" {
  description = "Bucket of the dedicated Cellar add-on, or null without dedicated_cellar: upload the datasets there."
  value       = var.dedicated_cellar ? clevercloud_cellar_bucket.oxigraph[0].id : null
}

output "cellar_access" {
  description = "Address and keys of the dedicated Cellar add-on, for an S3 client that uploads the datasets, or null without dedicated_cellar. Read it with: tofu output -json cellar_access"
  value       = var.dedicated_cellar ? { host = clevercloud_cellar.oxigraph[0].host, key_id = clevercloud_cellar.oxigraph[0].key_id, key_secret = clevercloud_cellar.oxigraph[0].key_secret } : null
  sensitive   = true
}
