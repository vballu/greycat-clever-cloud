# Tests of the root configuration with simulated providers: nothing is created. Values are fake test values.

mock_provider "clevercloud" {
  mock_resource "clevercloud_linux" {
    defaults = { id = "app_00000000-0000-0000-0000-000000000005" }
  }
  mock_resource "clevercloud_fsbucket" {
    defaults = { id = "bucket_00000000-0000-0000-0000-000000000007", host = "bucket-00000000-0000-0000-0000-000000000007-fsbucket.services.clever-cloud.com" }
  }
  mock_resource "clevercloud_networkgroup" {
    defaults = { id = "ng_00000000-0000-0000-0000-000000000008" }
  }
  mock_resource "clevercloud_cellar" {
    defaults = { id = "cellar_00000000-0000-0000-0000-000000000009", host = "cellar-c2.services.clever-cloud.com" }
  }
}
mock_provider "random" {
  mock_resource "random_id" {
    defaults = { hex = "a1b2c3" }
  }
  mock_resource "random_password" {
    defaults = { result = "testgeneratedvalue0123456789abcdefghijklmnopqrstu" }
  }
}
mock_provider "external" {
  mock_data "external" {
    defaults = { result = { commit = "0123456789abcdef0123456789abcdef01234567", tag = "fedcba9876543210fedcba9876543210fedcba98" } }
  }
}

variables {
  organisation     = "orga_00000000-0000-0000-0000-000000000001"
  clever_token     = "test-oauth-token"
  clever_secret    = "test-oauth-secret"
  state_passphrase = "test-passphrase-0123456789"
  code = {
    repository = "https://git.example.test/greycat-clever-cloud.git"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
}

run "deploys_the_default_program_with_the_code_alone" {
  command = plan
  assert {
    condition     = output.greycat_url == null && output.greycat_private_url == "http://app-00000000-0000-0000-0000-000000000005.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "The root configuration returns the addresses of GreyCat: private only by default."
  }
  assert {
    condition     = output.program == { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", folder = "examples/hello" }
    error_message = "Without a program, the root configuration deploys examples/hello of this repository at the commit deployed."
  }
  assert {
    condition     = keys(output.account_passwords) == ["reader", "sensor"] && output.admin_password == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "The default program gets the accounts of examples/hello, and the root configuration returns the passwords."
  }
  assert {
    condition     = output.code.commit == "0123456789abcdef0123456789abcdef01234567" && output.restic_repository == null && output.applications == { greycat = "app_00000000-0000-0000-0000-000000000005" }
    error_message = "The root configuration returns the checked code, and no backup without backup."
  }
}

run "a_program_of_your_own" {
  command = plan
  variables {
    program          = { repository = "https://git.example.test/my-program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "server" }
    accounts         = { writer = "writer" }
    admin_role       = "writer"
    launcher         = {}
    program_settings = {}
  }
  assert {
    condition     = output.program == { repository = "https://git.example.test/my-program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "server" }
    error_message = "A program of your own reaches the module."
  }
  assert {
    condition     = keys(output.account_passwords) == ["writer"]
    error_message = "The accounts of your own program replace those of examples/hello."
  }
}

run "backups_pass_through" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  assert {
    condition     = output.applications.backup == "app_00000000-0000-0000-0000-000000000005"
    error_message = "The backup application reaches the module."
  }
}

run "s3_bucket_of_the_installation_passes_through" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      compression    = "max"
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", prefix = "restic" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
    backup_repository_password   = "test-existing-restic-password"
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test/greycat-backups/restic" && output.restic_password == "test-existing-restic-password"
    error_message = "The S3 bucket of the installation, its keys and the password of its repository reach the module."
  }
}

run "s3_bucket_without_keys_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups" }
    }
  }
  expect_failures = [var.backup_repository_key_id, var.backup_repository_key_secret]
}

run "unknown_compression_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, compression = "fastest" }
  }
  expect_failures = [var.backup]
}

run "short_passphrase_refused" {
  command = plan
  variables {
    state_passphrase = "short"
  }
  expect_failures = [var.state_passphrase]
}
