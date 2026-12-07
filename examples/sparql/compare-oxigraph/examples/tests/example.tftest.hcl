# Tests of the root configuration with simulated providers: nothing is created. Values are fake test values.

mock_provider "clevercloud" {
  mock_resource "clevercloud_linux" {
    defaults = { id = "app_00000000-0000-0000-0000-000000000005" }
  }
  mock_resource "clevercloud_fsbucket" {
    defaults = { id = "bucket_00000000-0000-0000-0000-000000000004", host = "bucket-00000000-0000-0000-0000-000000000004-fsbucket.services.clever-cloud.com" }
  }
  mock_resource "clevercloud_networkgroup" {
    defaults = { id = "ng_00000000-0000-0000-0000-000000000008", network = "10.101.0.0/16" }
  }
  mock_resource "clevercloud_cellar" {
    defaults = { id = "cellar_00000000-0000-0000-0000-000000000007", host = "cellar-c2.services.clever-cloud.com", key_id = "TESTKEYID", key_secret = "test-key-secret" }
  }
}
mock_provider "external" {
  mock_data "external" {
    defaults = { result = { commit = "0123456789abcdef0123456789abcdef01234567", tag = "fedcba9876543210fedcba9876543210fedcba98" } }
  }
}
mock_provider "random" {
  mock_resource "random_id" {
    defaults = { hex = "a1b2c3" }
  }
  mock_resource "random_password" {
    defaults = { result = "testgeneratedvalue0123456789abc" }
  }
}

variables {
  organisation     = "orga_00000000-0000-0000-0000-000000000001"
  clever_token     = "test-oauth-token"
  clever_secret    = "test-oauth-secret"
  state_passphrase = "test-passphrase-0123456789"
  code = {
    repository = "file:///tmp/greycat-clever-cloud"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
}

run "wired_to_the_module" {
  command = plan
  assert {
    condition     = output.oxigraph_url == null && output.private_url == "http://app-00000000-0000-0000-0000-000000000005.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "The root configuration returns the private address of the gate, and no public one by default."
  }
  assert {
    condition     = output.network_group == "ng_00000000-0000-0000-0000-000000000008" && output.restic_password == null && output.restic_repository == null
    error_message = "The root configuration returns the Network Group of the module, and no backup output without backup."
  }
  assert {
    condition     = output.password == "testgeneratedvalue0123456789abc"
    error_message = "The root configuration returns the password of the gate."
  }
  assert {
    condition     = length(clevercloud_cellar.oxigraph) == 0 && output.cellar_bucket == null && output.cellar_access == null
    error_message = "No Cellar add-on without dedicated_cellar."
  }
}

run "short_passphrase_refused" {
  command = plan
  variables {
    state_passphrase = "short"
  }
  expect_failures = [var.state_passphrase]
}

run "dedicated_cellar" {
  command = plan
  variables {
    dedicated_cellar = true
    load             = { sources = [{ graph = "https://example.org/graph", source = "sample.nt" }] }
    backup           = { interval_hours = 24, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 30 }
  }
  assert {
    condition     = clevercloud_cellar.oxigraph[0].name == "oxigraph-cellar" && clevercloud_cellar_bucket.oxigraph[0].id == "oxigraph-a1b2c3"
    error_message = "dedicated_cellar creates a Cellar add-on and a bucket for this installation."
  }
  assert {
    condition     = clevercloud_cellar_bucket.oxigraph[0].cellar_id == "cellar_00000000-0000-0000-0000-000000000007" && output.cellar_bucket == "oxigraph-a1b2c3"
    error_message = "The bucket belongs to the dedicated add-on, and is returned for the uploads."
  }
  assert {
    condition     = output.cellar_access.host == "cellar-c2.services.clever-cloud.com"
    error_message = "The address and keys of the dedicated add-on are returned, as a sensitive output."
  }
}

run "dedicated_and_given_cellar_refused" {
  command = plan
  variables {
    dedicated_cellar = true
    cellar           = { id = "cellar_00000000-0000-0000-0000-000000000001", bucket = "data-sets" }
  }
  expect_failures = [var.dedicated_cellar]
}

run "backup_to_an_s3_bucket_of_the_installation" {
  command = plan
  variables {
    backup                       = { interval_hours = 24, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 30, compression = "max", repository = { endpoint = "https://s3.example.test", bucket = "backups" } }
    backup_repository_key_id     = "TESTKEYID"
    backup_repository_key_secret = "test-key-secret"
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test/backups/oxigraph" && output.restic_password == "testgeneratedvalue0123456789abc"
    error_message = "backup, with its repository and keys, reaches the module, which returns the repository and its password."
  }
}
