# An Oxigraph SPARQL server on Clever Cloud, from the module of the folder above, examples/sparql/compare-oxigraph.
# Every module setting is a variable of this configuration. The module's variables.tf describes each setting.

module "oxigraph" {
  source = "./.."

  organisation        = var.organisation
  clever_token        = var.clever_token
  clever_secret       = var.clever_secret
  region              = var.region
  name                = var.name
  network_group       = var.network_group
  public_access       = var.public_access
  oxigraph_domain     = var.oxigraph_domain
  code                = var.code
  signers             = var.signers
  oxigraph_release    = var.oxigraph_release
  oxigraph_flavor     = var.oxigraph_flavor
  start_seconds       = var.start_seconds
  writable            = var.writable
  union_default_graph = var.union_default_graph
  query_page          = var.query_page
  username            = var.username
  cellar              = var.dedicated_cellar ? { id = clevercloud_cellar.oxigraph[0].id, bucket = clevercloud_cellar_bucket.oxigraph[0].id } : var.cellar
  # The dedicated bucket belongs to this installation alone: destroy with force_destroy_data empties it. A bucket given
  # as cellar may be shared, each installation in its own restic/<name>: this configuration never passes keys that
  # would empty it.
  cellar_keys = var.dedicated_cellar ? {
    host       = clevercloud_cellar.oxigraph[0].host
    key_id     = clevercloud_cellar.oxigraph[0].key_id
    key_secret = clevercloud_cellar.oxigraph[0].key_secret
  } : null
  load                         = var.load
  backup                       = var.backup
  backup_repository_key_id     = var.backup_repository_key_id
  backup_repository_key_secret = var.backup_repository_key_secret
  backup_repository_password   = var.backup_repository_password
  restic_release               = var.restic_release
  force_destroy_data           = var.force_destroy_data
}

# A Cellar add-on and a bucket of their own, when dedicated_cellar is true: the datasets to load and the backups.
# Bucket names are shared by every Cellar user: a random suffix keeps this one free.
resource "random_id" "cellar_bucket" {
  count       = var.dedicated_cellar ? 1 : 0
  byte_length = 3
}

resource "clevercloud_cellar" "oxigraph" {
  count  = var.dedicated_cellar ? 1 : 0
  name   = "${var.name}-cellar"
  region = var.region
}

# Cellar deletes a bucket only when it is empty: with force_destroy_data, destroy empties it first, once the
# application is deleted (module.oxigraph, terraform_data.cellar_bucket_emptying; docs/operations.md, Destroy).
resource "clevercloud_cellar_bucket" "oxigraph" {
  count     = var.dedicated_cellar ? 1 : 0
  id        = "${var.name}-${random_id.cellar_bucket[0].hex}"
  cellar_id = clevercloud_cellar.oxigraph[0].id
}
