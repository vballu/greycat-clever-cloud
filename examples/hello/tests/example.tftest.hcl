# Tests of the root module with simulated providers: nothing is created. Values are fake test values.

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
# One result for every external data source: the commit of the code, and on cke the Network Group of the cluster.
mock_provider "external" {
  mock_data "external" {
    defaults = { result = {
      commit  = "0123456789abcdef0123456789abcdef01234567"
      id      = "ng_00000000-0000-0000-0000-000000000008"
      network = "10.105.0.0/16"
      domain  = "kubernetes-apiserver_01TESTCLUSTER0000000000000000.m.ng_00000000-0000-0000-0000-000000000008.cc-ng.cloud"
    } }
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

run "linux_deploys_the_program_of_this_folder" {
  command = plan
  variables {
    target = "linux"
  }
  assert {
    condition     = length(module.linux) == 1 && length(module.cke) == 0
    error_message = "target = linux uses deploy/linux alone."
  }
  assert {
    condition     = output.greycat_url == null && output.port_forward_command == null
    error_message = "Without public_domain, GreyCat has no public address."
  }
  assert {
    condition     = output.account_passwords["sensor"] == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "The root module returns the passwords of the accounts."
  }
}

run "cke_deploys_the_program_of_this_folder" {
  command = plan
  variables {
    target = "cke"
  }
  assert {
    condition     = length(module.linux) == 0 && length(module.cke) == 1 && output.greycat_url == null
    error_message = "target = cke uses deploy/cke alone."
  }
}

run "greycat_settings_reach_greycat_on_linux" {
  command = plan
  variables {
    target           = "linux"
    greycat_settings = { GREYCAT_REQUEST_TTL = "300s" }
  }
  assert {
    condition     = module.linux[0].greycat_settings == tomap({ GREYCAT_REQUEST_TTL = "300s" })
    error_message = "greycat_settings reach the GreyCat application."
  }
}

run "greycat_settings_reach_greycat_on_cke" {
  command = plan
  variables {
    target           = "cke"
    greycat_settings = { GREYCAT_REQUEST_TTL = "300s" }
  }
  assert {
    condition     = module.cke[0].greycat_settings == tomap({ GREYCAT_REQUEST_TTL = "300s" })
    error_message = "greycat_settings reach the GreyCat pod."
  }
}

run "sizes_reach_the_pod_and_its_volume_on_cke" {
  command = plan
  variables {
    target                 = "cke"
    greycat_cache          = "20GB"
    greycat_cpu            = "6"
    greycat_memory_request = "24Gi"
    greycat_memory_limit   = "28Gi"
    volume_size            = "200Gi"
  }
  assert {
    condition     = module.cke[0].sizing == { cpu = "6", memory_request = "24Gi", memory_limit = "28Gi", cache = "20GB", volume_size = "200Gi" }
    error_message = "The cache, the resources of the pod and the size of its volume reach deploy/cke."
  }
}

run "sizes_left_null_take_the_defaults_of_deploy_cke" {
  command = plan
  variables {
    target = "cke"
  }
  assert {
    condition     = module.cke[0].sizing == { cpu = "2", memory_request = "4Gi", memory_limit = "6Gi", cache = "1GB", volume_size = "20Gi" }
    error_message = "Without sizes, the pod and its volume take the defaults of deploy/cke, and the cache the default of this example."
  }
}

run "unknown_target_refused" {
  command = plan
  variables {
    target = "docker"
  }
  expect_failures = [var.target]
}

run "short_passphrase_refused" {
  command = plan
  variables {
    target           = "linux"
    state_passphrase = "short"
  }
  expect_failures = [var.state_passphrase]
}

run "backups_reach_deploy_linux" {
  command = plan
  variables {
    target = "linux"
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  assert {
    condition     = output.applications.backup == "app_00000000-0000-0000-0000-000000000005" && output.restic_repository == "s3:https://cellar-c2.services.clever-cloud.com/hello-backup-a1b2c3/restic"
    error_message = "backup reaches deploy/linux, which creates the backup application and its Cellar add-on."
  }
  assert {
    condition     = output.restic_password == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "The root module returns the key of the restic repository."
  }
}

run "s3_bucket_of_the_installation_reaches_deploy_linux" {
  command = plan
  variables {
    target = "linux"
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", prefix = "hello" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
    backup_repository_password   = "test-existing-restic-password"
    restic_release               = { version = "0.18.1", sha256 = "0000000000000000000000000000000000000000000000000000000000000001" }
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test/greycat-backups/hello" && output.restic_password == "test-existing-restic-password"
    error_message = "The S3 bucket of the installation, its keys and the password of its repository reach deploy/linux."
  }
  assert {
    condition     = module.linux[0].applications.backup == "app_00000000-0000-0000-0000-000000000005"
    error_message = "The backup application uses the bucket of the installation."
  }
}

run "no_backup_by_default" {
  command = plan
  variables {
    target = "linux"
  }
  assert {
    condition     = output.restic_repository == null && output.restic_password == null && output.applications == { greycat = "app_00000000-0000-0000-0000-000000000005" }
    error_message = "Without backup, there is no backup application and no restic repository."
  }
}

run "backup_on_cke_refused" {
  command = plan
  variables {
    target = "cke"
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  expect_failures = [var.backup]
}

run "node_port_reaches_deploy_cke" {
  command = plan
  variables {
    target    = "cke"
    node_port = 30999
  }
  assert {
    condition     = endswith(output.greycat_private_url, ".cc-ng.cloud:30999")
    error_message = "node_port reaches deploy/cke, and the private address of GreyCat."
  }
}

run "cke_without_node_port" {
  command = plan
  variables {
    target           = "cke"
    node_port        = null
    cluster_topology = { type = "ALL_IN_ONE", flavor = "XL", replication_factor = 3 }
  }
  assert {
    condition     = output.greycat_private_url == null && output.network_group == null
    error_message = "With node_port = null, a cluster of several nodes is deployed, reached through kubectl port-forward only."
  }
}
