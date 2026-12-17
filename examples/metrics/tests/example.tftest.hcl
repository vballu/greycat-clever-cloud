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
    condition     = output.account_passwords["loader"] == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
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

run "no_loader_by_default" {
  command = plan
  variables {
    target = "linux"
  }
  assert {
    condition     = length(clevercloud_linux.loader) == 0 && length(terraform_data.loader_single_instance) == 0 && output.loader_application == null
    error_message = "Without loader, no loader application."
  }
  assert {
    condition     = keys(output.account_passwords) == ["loader"]
    error_message = "Without loader, no automate account in GreyCat."
  }
}

run "loader_on_linux" {
  command = plan
  variables {
    target = "linux"
    loader = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000011"
      cellar_bucket = "metrics-export"
      prefix        = "series-metrics/24h-1700000000/"
    }
  }
  assert {
    condition     = length(clevercloud_linux.loader) == 1 && length(terraform_data.loader_single_instance) == 1 && output.loader_application == "app_00000000-0000-0000-0000-000000000005"
    error_message = "With loader, the loader application is created, on one instance at a time."
  }
  assert {
    condition     = one([for g in clevercloud_linux.loader[0].networkgroups : g.networkgroup_id]) == "ng_00000000-0000-0000-0000-000000000008" && module.linux[0].network_group == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "The loader joins the Network Group of GreyCat."
  }
  assert {
    condition     = clevercloud_linux.loader[0].dependencies == toset(["cellar_00000000-0000-0000-0000-000000000011"])
    error_message = "The Cellar add-on is linked to the loader: its keys reach it from the platform, not from this configuration."
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["TASK"] == "load" && clevercloud_linux.loader[0].environment["TARGET_NAME"] == "metrics" && clevercloud_linux.loader[0].environment["TARGET_URL"] == "http://app-00000000-0000-0000-0000-000000000005.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "The loader runs the load task against GreyCat at its address inside the Network Group, its journals under results/<name>/."
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["CELLAR_BUCKET"] == "metrics-export" && clevercloud_linux.loader[0].environment["SOURCE_PREFIX"] == "series-metrics/24h-1700000000/" && clevercloud_linux.loader[0].environment["FILES_PER_LOT"] == "16" && clevercloud_linux.loader[0].environment["MAX_STORE_GB"] == "0"
    error_message = "The bucket, the folder of the objects, 16 objects per import and no store limit by default reach the loader."
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["GC_AUTOMATE_PASSWORD"] == "testgeneratedvalue0123456789abcdefghijklmnopqrstu" && contains(keys(output.account_passwords), "automate")
    error_message = "With loader, GreyCat gets the automate account, and the loader its password."
  }
  assert {
    condition     = jsonencode(sort(keys(clevercloud_linux.loader[0].environment))) == jsonencode(["CELLAR_BUCKET", "FILES_PER_LOT", "GC_AUTOMATE_PASSWORD", "MAX_STORE_GB", "SOURCE_PREFIX", "TARGET_NAME", "TARGET_URL", "TASK"])
    error_message = "The loader gets the password of its account and nothing else secret: no admin password, no Cellar key."
  }
  assert {
    condition     = length(clevercloud_linux.loader[0].vhosts) == 0 && clevercloud_linux.loader[0].min_instance_count == 1 && clevercloud_linux.loader[0].max_instance_count == 1 && clevercloud_linux.loader[0].smallest_flavor == "M"
    error_message = "The loader is one M instance without public domain."
  }
  assert {
    condition     = clevercloud_linux.loader[0].run_command == "./examples/metrics/loader/start.sh"
    error_message = "The loader is started by start.sh, from the root of the repository."
  }
  assert {
    condition     = clevercloud_linux.loader[0].deployment.repository == "https://git.example.test/greycat-clever-cloud.git" && clevercloud_linux.loader[0].deployment.commit == "0123456789abcdef0123456789abcdef01234567"
    error_message = "The loader deploys this repository at the commit of GreyCat, checked by the module."
  }
}

run "loader_on_cke" {
  command = plan
  variables {
    target = "cke"
    loader = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000011"
      cellar_bucket = "metrics-export"
      prefix        = "series-metrics/24h-1700000000/"
      flavor        = "L"
      files_per_lot = 32
      max_store_gb  = 40
    }
  }
  assert {
    condition     = one([for g in clevercloud_linux.loader[0].networkgroups : g.networkgroup_id]) == module.cke[0].network_group && module.cke[0].network_group == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "On cke, the loader joins the Network Group of the cluster."
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["TARGET_URL"] == "http://kubernetes-apiserver_01TESTCLUSTER0000000000000000.m.ng_00000000-0000-0000-0000-000000000008.cc-ng.cloud:30880"
    error_message = "On cke, the loader reaches GreyCat on the NodePort of the cluster, at the domain name of its nodes in the group."
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["GC_AUTOMATE_PASSWORD"] == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "On cke, the loader receives the password that the module generated for the automate account."
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["FILES_PER_LOT"] == "32" && clevercloud_linux.loader[0].environment["MAX_STORE_GB"] == "40" && clevercloud_linux.loader[0].smallest_flavor == "L"
    error_message = "The lot size, the store limit and the flavor reach the loader."
  }
}

run "loader_without_a_cellar_add_on_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "bucket_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "export/" }
  }
  expect_failures = [var.loader]
}

run "loader_prefix_from_the_root_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "/export/" }
  }
  expect_failures = [var.loader]
}

run "loader_empty_prefix_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "" }
  }
  expect_failures = [var.loader]
}

run "loader_lot_of_zero_files_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "export/", files_per_lot = 0 }
  }
  expect_failures = [var.loader]
}

run "loader_negative_store_limit_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "export/", max_store_gb = -1 }
  }
  expect_failures = [var.loader]
}

run "loader_flavor_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "export/", flavor = "huge" }
  }
  expect_failures = [var.loader]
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

run "backup_off_by_default_with_its_start_check" {
  command = plan
  variables {
    target = "linux"
  }
  assert {
    condition     = length(local.program_settings) == 0 && local.start_check == "backup::backup_registrations"
    error_message = "The scheduled backup of the program is off by default (no METRICS_BACKUP_HOURS: the launcher's range is 1 to 8760), and its start check is declared."
  }
  assert {
    condition     = local.launcher.ranges == ["METRICS_BACKUP_HOURS:1:8760"] && local.launcher.prefixes == ["METRICS_"]
    error_message = "The launcher checks METRICS_BACKUP_HOURS."
  }
}

run "backup_hours_reach_the_program_on_cke" {
  command = plan
  variables {
    target       = "cke"
    backup_hours = 24
  }
  assert {
    condition     = length(local.program_settings) == 1 && lookup(local.program_settings, "METRICS_BACKUP_HOURS", "") == "24"
    error_message = "backup_hours reaches the program as METRICS_BACKUP_HOURS."
  }
}

run "backup_hours_out_of_range_refused" {
  command = plan
  variables {
    target       = "linux"
    backup_hours = 8761
  }
  expect_failures = [var.backup_hours]
}

run "backup_hours_fraction_refused" {
  command = plan
  variables {
    target       = "linux"
    backup_hours = 1.5
  }
  expect_failures = [var.backup_hours]
}

run "backups_reach_deploy_linux" {
  command = plan
  variables {
    target = "linux"
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  assert {
    condition     = output.applications.backup == "app_00000000-0000-0000-0000-000000000005" && output.restic_repository == "s3:https://cellar-c2.services.clever-cloud.com/metrics-backup-a1b2c3/restic"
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
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", prefix = "metrics" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
    backup_repository_password   = "test-existing-restic-password"
    restic_release               = { version = "0.18.1", sha256 = "0000000000000000000000000000000000000000000000000000000000000001" }
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test/greycat-backups/metrics" && output.restic_password == "test-existing-restic-password"
    error_message = "The S3 bucket of the installation, its keys and the password of its repository reach deploy/linux."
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

run "backup_hours_with_backup_refused" {
  command = plan
  variables {
    target       = "linux"
    backup_hours = 24
    backup       = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  expect_failures = [var.backup_hours]
}

run "backup_hours_alone_on_linux" {
  command = plan
  variables {
    target       = "linux"
    backup_hours = 24
  }
  assert {
    condition     = lookup(local.program_settings, "METRICS_BACKUP_HOURS", "") == "24" && output.restic_repository == null
    error_message = "The program's own backup goes without the backups of deploy/linux."
  }
}

run "loader_prepares_the_raw_extraction" {
  command = plan
  variables {
    target = "linux"
    loader = {
      cellar_id      = "cellar_00000000-0000-0000-0000-000000000011"
      cellar_bucket  = "metrics-export"
      prefix         = "raw-metrics/24h-1700000000/"
      task           = "prepare"
      prepare_prefix = "series-metrics/24h-1700000000/"
    }
  }
  assert {
    condition     = clevercloud_linux.loader[0].environment["TASK"] == "prepare" && clevercloud_linux.loader[0].environment["SOURCE_PREFIX"] == "raw-metrics/24h-1700000000/" && clevercloud_linux.loader[0].environment["PREPARE_PREFIX"] == "series-metrics/24h-1700000000/"
    error_message = "The preparation reads the raw extraction and writes the prepared series."
  }
}

run "loader_prepare_without_its_folder_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "raw-metrics/24h-1700000000/", task = "prepare" }
  }
  expect_failures = [var.loader]
}

run "loader_prepare_folder_with_load_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "series-metrics/24h-1700000000/", prepare_prefix = "series-metrics/x/" }
  }
  expect_failures = [var.loader]
}

run "loader_unknown_task_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "series-metrics/24h-1700000000/", task = "lod" }
  }
  expect_failures = [var.loader]
}

run "loader_prepare_folder_inside_the_raw_folder_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "raw-metrics/24h-1700000000/", task = "prepare", prepare_prefix = "raw-metrics/24h-1700000000/series/" }
  }
  expect_failures = [var.loader]
}

run "loader_prepare_folder_equal_to_the_raw_folder_refused" {
  command = plan
  variables {
    target = "linux"
    loader = { cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "metrics-export", prefix = "raw-metrics/24h-1700000000/", task = "prepare", prepare_prefix = "raw-metrics/24h-1700000000/" }
  }
  expect_failures = [var.loader]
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

run "loader_on_cke_without_node_port_refused" {
  command = plan
  variables {
    target    = "cke"
    node_port = null
    loader = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000011"
      cellar_bucket = "metrics-export"
      prefix        = "series-metrics/24h-1700000000/"
    }
  }
  expect_failures = [clevercloud_linux.loader]
}
