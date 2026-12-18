# Tests of the module with simulated providers: nothing is created and no API is called.
# Every run is a plan: the local-exec steps, which call Clever Cloud, never run in the tests.
# Values below are fake test values, not secrets.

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
    defaults = { result = "testgeneratedvalue0123456789abcdefghijklmnopqrstu" }
  }
}

variables {
  organisation  = "orga_00000000-0000-0000-0000-000000000001"
  clever_token  = "test-oauth-token"
  clever_secret = "test-oauth-secret"
  code = {
    repository = "file:///tmp/greycat-clever-cloud"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
  program    = { folder = "examples/hello" }
  accounts   = { sensor = "sensor", reader = "reader", dashboard = "reader" }
  admin_role = "reader"
}

run "defaults" {
  command = plan

  assert {
    condition     = length(clevercloud_linux.greycat.vhosts) == 0 && !clevercloud_linux.greycat.redirect_https
    error_message = "GreyCat has no public domain by default."
  }
  assert {
    condition     = output.greycat_url == null
    error_message = "No public address without public_domain."
  }
  assert {
    condition     = clevercloud_linux.greycat.min_instance_count == 1 && clevercloud_linux.greycat.max_instance_count == 1
    error_message = "GreyCat runs on one instance."
  }
  assert {
    condition     = clevercloud_linux.greycat.smallest_flavor == clevercloud_linux.greycat.biggest_flavor
    error_message = "One instance size, no autoscaling."
  }
  assert {
    condition     = terraform_data.greycat_single_instance.triggers_replace[0] == clevercloud_linux.greycat.id
    error_message = "Zero-downtime deployment is turned off for the GreyCat application."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["CC_FS_BUCKET"] == "/deploy/linux/store:bucket-00000000-0000-0000-0000-000000000007-fsbucket.services.clever-cloud.com"
    error_message = "The FS Bucket is mounted on deploy/linux/store of the deployed repository, where the scripts of the module work."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["CC_HEALTH_CHECK_PATH"] == "/ready"
    error_message = "A GreyCat deployment passes only once GET /ready answers: every account of the start is set up."
  }
  assert {
    condition     = contains(clevercloud_linux.greycat.dependencies, "bucket_00000000-0000-0000-0000-000000000007")
    error_message = "The FS Bucket is linked to GreyCat."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.greycat.environment), "GC_STORE_DIR")
    error_message = "clevercloud/greycat.sh sets GC_STORE_DIR on the mount, after checking it."
  }
  assert {
    condition     = clevercloud_linux.greycat.build_command == "./deploy/linux/clevercloud/build.sh" && clevercloud_linux.greycat.run_command == "./deploy/linux/clevercloud/greycat.sh"
    error_message = "GreyCat builds and starts through the scripts of the module, from the root of the repository."
  }
  assert {
    condition     = clevercloud_linux.greycat.deployment.repository == "file:///tmp/greycat-clever-cloud" && clevercloud_linux.greycat.deployment.commit == "0123456789abcdef0123456789abcdef01234567"
    error_message = "GreyCat deploys code.commit of this repository."
  }
  assert {
    condition     = data.external.source_commit.query.repository == "file:///tmp/greycat-clever-cloud" && data.external.source_commit.query.module == path.module
    error_message = "The commit of the module code is looked for in code.repository."
  }
  assert {
    condition     = length(data.external.signed_tag) == 0
    error_message = "Without code.version, no tag is checked."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.greycat.environment) : k if contains(["PROGRAM_AUTHENTICATION", "PROGRAM_REPOSITORY", "PROGRAM_COMMIT", "PROGRAM_START_CHECK", "BACKUP_INTERVAL_HOURS"], k)]) == 0
    error_message = "A program of this repository needs no repository, commit or credentials; no start check and no backups by default."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_FOLDER"] == "examples/hello"
    error_message = "The build copies the program from its folder."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_ACCOUNTS"] == "dashboard:reader:GC_DASHBOARD_PASSWORD reader:reader:GC_READER_PASSWORD sensor:sensor:GC_SENSOR_PASSWORD"
    error_message = "deploy/launcher/project.sh receives each account of the program as account:role:setting, two of them on one role."
  }
  assert {
    condition     = alltrue([for k in ["GC_SENSOR_PASSWORD", "GC_READER_PASSWORD", "GC_DASHBOARD_PASSWORD", "GC_ADMIN_PASSWORD"] : length(clevercloud_linux.greycat.environment[k]) >= 32])
    error_message = "Every account has a password of 32 characters or more, as the launcher requires."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.greycat.environment) : k if contains(["PROGRAM_PREFIXES", "PROGRAM_SETTING_NAMES", "PROGRAM_CEILINGS", "PROGRAM_RANGES", "PROGRAM_BUILD_HOOK", "PROGRAM_CHECKSUMS_FILE", "PROGRAM_FILES_ON_STORE", "PROGRAM_WARM_UP_FUNCTION", "PROGRAM_WARM_UP_ARGUMENTS", "PROGRAM_WARM_UP_ACCOUNT", "PROGRAM_WARM_UP_PASSWORD", "PROGRAM_WARM_UP_FILE"], k)]) == 0
    error_message = "Without launcher, no declaration beyond the accounts: the launcher takes its neutral values."
  }
  assert {
    condition     = random_password.account["sensor"].length == 48 && !random_password.account["sensor"].special && random_password.admin.length == 48
    error_message = "Generated passwords: 48 letters and digits."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_ADMIN_ROLE"] == "reader" && !contains(keys(clevercloud_linux.greycat.environment), "GC_ADMIN_ROLE") && clevercloud_linux.greycat.environment["GC_CACHE"] == "1GB"
    error_message = "The admin account has the role that the installation chose, declared to the launcher; the cache fits the default size."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.greycat.environment) : k if startswith(k, "GREYCAT_") || startswith(k, "PROJECT_")]) == 0
    error_message = "No GREYCAT_ setting by default, and no PROJECT_ variable: only project.sh declares to the launcher."
  }
  assert {
    condition     = length(module.network_group) == 1 && module.network_group[0].name == "greycat-network" && module.network_group[0].description == "Private network of GreyCat"
    error_message = "By default, the module creates a Network Group of this installation alone."
  }
  assert {
    condition     = clevercloud_linux.greycat.build_flavor == null && clevercloud_linux.greycat.environment["SCENARIO_BUILD_FLAVOR"] == "S"
    error_message = "By default, GreyCat builds on its own instance, at greycat_flavor, and its environment names that size."
  }
  assert {
    condition     = one([for g in clevercloud_linux.greycat.networkgroups : g.networkgroup_id]) == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "GreyCat joins the Network Group."
  }
  assert {
    condition     = output.greycat_private_url == "http://app-00000000-0000-0000-0000-000000000005.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "GreyCat is reached at its platform name inside the Network Group."
  }
  assert {
    condition     = length(clevercloud_linux.backup) == 0 && length(clevercloud_cellar.backup) == 0
    error_message = "Backups are off by default."
  }
  assert {
    condition     = terraform_data.data_guard.input == "false" && terraform_data.applications_guard.input == "false"
    error_message = "The store is kept on destroy by default."
  }
  assert {
    condition     = output.code == { repository = "file:///tmp/greycat-clever-cloud", commit = "0123456789abcdef0123456789abcdef01234567" } && output.name == "greycat" && output.organisation == "orga_00000000-0000-0000-0000-000000000001"
    error_message = "The outputs name this repository at the deployed commit, and the installation, for the applications of an extension."
  }
  assert {
    condition     = keys(output.account_passwords) == ["dashboard", "reader", "sensor"]
    error_message = "One password per account of the program."
  }
}

run "launcher_declarations" {
  command = plan
  variables {
    launcher = {
      prefixes       = ["SENSORS_", "PLANT_"]
      settings       = ["SENSORS_LABEL"]
      ceilings       = ["SENSORS_COUNT_MAX"]
      ranges         = ["SENSORS_VALUE_MAX:1:1000", "PLANT_ZONE:1:9"]
      build_hook     = "tools/write_tests.sh"
      checksums_file = "tools/checksums.txt"
      files_on_store = true
      warm_up        = { function = "sensors::summary", arguments = "true,null", account = "dashboard", file = "tools/warm_up.txt" }
    }
    program_settings = { SENSORS_LABEL = "plant 1", SENSORS_VALUE_MAX = "100" }
  }
  assert {
    condition = (
      clevercloud_linux.greycat.environment["PROGRAM_PREFIXES"] == "SENSORS_ PLANT_" &&
      clevercloud_linux.greycat.environment["PROGRAM_SETTING_NAMES"] == "SENSORS_LABEL" &&
      clevercloud_linux.greycat.environment["PROGRAM_CEILINGS"] == "SENSORS_COUNT_MAX" &&
      clevercloud_linux.greycat.environment["PROGRAM_RANGES"] == "SENSORS_VALUE_MAX:1:1000 PLANT_ZONE:1:9"
    )
    error_message = "The prefixes and the settings of the program reach deploy/launcher/project.sh."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_BUILD_HOOK"] == "tools/write_tests.sh" && clevercloud_linux.greycat.environment["PROGRAM_CHECKSUMS_FILE"] == "tools/checksums.txt" && clevercloud_linux.greycat.environment["PROGRAM_FILES_ON_STORE"] == "1"
    error_message = "The build hook, the checksums file and files/ on the FS Bucket reach deploy/launcher/project.sh."
  }
  assert {
    condition = (
      clevercloud_linux.greycat.environment["PROGRAM_WARM_UP_FUNCTION"] == "sensors::summary" &&
      clevercloud_linux.greycat.environment["PROGRAM_WARM_UP_ARGUMENTS"] == "true,null" &&
      clevercloud_linux.greycat.environment["PROGRAM_WARM_UP_ACCOUNT"] == "dashboard" &&
      clevercloud_linux.greycat.environment["PROGRAM_WARM_UP_PASSWORD"] == "GC_DASHBOARD_PASSWORD" &&
      clevercloud_linux.greycat.environment["PROGRAM_WARM_UP_FILE"] == "tools/warm_up.txt"
    )
    error_message = "The warm-up logs in with the password of its account."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["SENSORS_VALUE_MAX"] == "100"
    error_message = "A setting under a prefix of the program reaches GreyCat."
  }
}

run "warm_up_account_out_of_accounts_refused" {
  command = plan
  variables {
    launcher = { warm_up = { function = "sensors::summary", account = "nobody", file = "warm_up.txt" } }
  }
  expect_failures = [clevercloud_linux.greycat]
}

run "prefix_of_the_launcher_refused" {
  command = plan
  variables {
    launcher = { prefixes = ["GREYCAT_"] }
  }
  expect_failures = [var.launcher]
}

run "setting_out_of_the_prefixes_refused" {
  command = plan
  variables {
    launcher = { prefixes = ["SENSORS_"], settings = ["OTHER_LABEL"] }
  }
  expect_failures = [var.launcher]
}

run "bad_range_refused" {
  command = plan
  variables {
    launcher = { prefixes = ["SENSORS_"], ranges = ["SENSORS_VALUE_MAX:1"] }
  }
  expect_failures = [var.launcher]
}

run "build_hook_out_of_the_program_refused" {
  command = plan
  variables {
    launcher = { build_hook = "../clevercloud/build.sh" }
  }
  expect_failures = [var.launcher]
}

run "program_from_its_own_repository" {
  command = plan
  variables {
    program                = { repository = "https://git.example.test/program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "server" }
    program_authentication = "reader:test-read-token"
    start_check            = "startup::missing_registrations"
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_REPOSITORY"] == "https://git.example.test/program.git" && clevercloud_linux.greycat.environment["PROGRAM_COMMIT"] == "89abcdef0123456789abcdef0123456789abcdef" && clevercloud_linux.greycat.environment["PROGRAM_FOLDER"] == "server"
    error_message = "The build fetches the program at its commit."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_AUTHENTICATION"] == "reader:test-read-token"
    error_message = "Read credentials of a private program reach the build."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_START_CHECK"] == "startup::missing_registrations"
    error_message = "The start check reaches deploy/launcher/project.sh."
  }
}

run "signed_tag_checked" {
  command = plan
  variables {
    code    = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", version = "v1.0.0", authentication = "reader:test-read-token" }
    signers = "test@example.test namespaces=\"git\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestTestTestTestTestTestTestTestTestTestTest"
  }
  assert {
    condition     = data.external.signed_tag[0].query.repository == "https://git.example.test/greycat-clever-cloud.git" && data.external.signed_tag[0].query.version == "v1.0.0" && data.external.signed_tag[0].query.commit == "0123456789abcdef0123456789abcdef01234567"
    error_message = "With code.version, its signed tag is checked in code.repository against code.commit."
  }
  assert {
    condition     = clevercloud_linux.greycat.deployment.repository == "https://git.example.test/greycat-clever-cloud.git"
    error_message = "The applications deploy code.repository."
  }
}

run "signed_tag_without_signers_refused" {
  command = plan
  variables {
    code = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", version = "v1.0.0" }
  }
  expect_failures = [data.external.signed_tag]
}

run "public_domain_and_given_network_group" {
  command = plan
  variables {
    public_domain = "greycat.example.test"
    network_group = { id = "ng_00000000-0000-0000-0000-000000000010" }
  }
  assert {
    condition     = one(clevercloud_linux.greycat.vhosts).fqdn == "greycat.example.test" && clevercloud_linux.greycat.redirect_https && output.greycat_url == "https://greycat.example.test"
    error_message = "public_domain gives GreyCat that domain, over HTTPS."
  }
  assert {
    condition     = length(module.network_group) == 0 && endswith(output.greycat_private_url, ".m.ng-00000000-0000-0000-0000-000000000010.cc-ng.cloud:8080")
    error_message = "A given Network Group is used, none is created."
  }
}

run "build_size_reaches_the_environment" {
  # The provider updates build_flavor without a deployment, and restarts an application whose environment changes:
  # a change of the build size thus deploys GreyCat again.
  command = plan
  variables {
    greycat_build_flavor = "M"
  }
  assert {
    condition     = clevercloud_linux.greycat.build_flavor == "M" && clevercloud_linux.greycat.environment["SCENARIO_BUILD_FLAVOR"] == "M"
    error_message = "The GreyCat build size reaches its environment."
  }
}

run "build_on_an_s_below_s" {
  # GCL tests soon run out of memory on the 1 GiB of an XS.
  command = plan
  variables {
    greycat_flavor = "XS"
    greycat_cache  = "512MB"
  }
  assert {
    condition     = clevercloud_linux.greycat.build_flavor == "S" && clevercloud_linux.greycat.environment["SCENARIO_BUILD_FLAVOR"] == "S"
    error_message = "Below S, the GreyCat build runs on an S build instance by default."
  }
}

run "build_size_set_below_s_is_kept" {
  command = plan
  variables {
    greycat_flavor       = "M"
    greycat_build_flavor = "XS"
  }
  assert {
    condition     = clevercloud_linux.greycat.build_flavor == "XS" && clevercloud_linux.greycat.environment["SCENARIO_BUILD_FLAVOR"] == "XS"
    error_message = "A build size that is set is kept as it is, even below S."
  }
}

run "no_private_network" {
  command = plan
  variables {
    network_group = null
  }
  assert {
    condition     = length(module.network_group) == 0 && clevercloud_linux.greycat.networkgroups == null && output.greycat_private_url == null && output.network_group == null
    error_message = "network_group = null: no private network."
  }
}

run "settings_never_override_the_module" {
  command = plan
  variables {
    greycat_settings = { GREYCAT_REQUEST_TTL = "300s", GC_STORE_SIZE = "20GB" }
    program_settings = { SENSORS_LABEL = "plant 1" }
    admin_role       = "admin"
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["GREYCAT_REQUEST_TTL"] == "300s" && clevercloud_linux.greycat.environment["GC_STORE_SIZE"] == "20GB" && clevercloud_linux.greycat.environment["SENSORS_LABEL"] == "plant 1"
    error_message = "greycat_settings and program_settings reach GreyCat."
  }
  assert {
    condition     = output.greycat_settings == tomap({ GREYCAT_REQUEST_TTL = "300s", GC_STORE_SIZE = "20GB" })
    error_message = "The greycat_settings output gives the settings that the environment of the application holds, and those only."
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["PROGRAM_ADMIN_ROLE"] == "admin"
    error_message = "admin_role sets the role of the admin account, admin included when the installation chooses it."
  }
}

run "admin_role_required" {
  command = plan
  variables {
    admin_role = null
  }
  expect_failures = [var.admin_role]
}

run "code_commit_pinned" {
  command = plan
  variables {
    code   = { repository = "file:///tmp/greycat-clever-cloud", commit = "fedcba9876543210fedcba9876543210fedcba98" }
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  override_data {
    target = data.external.source_commit
    values = { result = { commit = "fedcba9876543210fedcba9876543210fedcba98" } }
  }
  assert {
    condition     = clevercloud_linux.greycat.deployment.commit == "fedcba9876543210fedcba9876543210fedcba98" && clevercloud_linux.backup[0].deployment.commit == "fedcba9876543210fedcba9876543210fedcba98"
    error_message = "Every application of this repository deploys the commit of the module code, which is the pinned commit."
  }
}

run "code_commit_other_than_the_module_code_refused" {
  command = plan
  variables {
    code = { repository = "file:///tmp/greycat-clever-cloud", commit = "fedcba9876543210fedcba9876543210fedcba98" }
  }
  expect_failures = [data.external.source_commit]
}

run "bad_code_commit_refused" {
  command = plan
  variables {
    code = { repository = "file:///tmp/greycat-clever-cloud", commit = "main" }
  }
  expect_failures = [var.code]
}

run "restore_from_a_file" {
  command = plan
  variables {
    greycat_settings = { GC_MAINTENANCE = "restore", GC_RESTORE_URL = "file:///app/deploy/linux/store/restore-requested.gcbkp" }
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["GC_RESTORE_URL"] == "file:///app/deploy/linux/store/restore-requested.gcbkp"
    error_message = "A file:// restore address reaches GreyCat."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.greycat.environment), "CC_HEALTH_CHECK_PATH")
    error_message = "A restore never answers GET /ready: the deployment that restores has no health check path."
  }
}

run "compaction_has_no_ready_check" {
  command = plan
  variables {
    greycat_settings = { GC_MAINTENANCE = "defrag" }
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.greycat.environment), "CC_HEALTH_CHECK_PATH")
    error_message = "A compaction answers 404 on GET /ready until it ends: the deployment has no health check path."
  }
}

run "empty_maintenance_keeps_the_ready_check" {
  command = plan
  variables {
    greycat_settings = { GC_MAINTENANCE = "" }
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["CC_HEALTH_CHECK_PATH"] == "/ready"
    error_message = "An empty GC_MAINTENANCE is a normal start for the launcher: the deployment waits for GET /ready."
  }
}

run "restore_url_other_than_a_file_refused" {
  command = plan
  variables {
    greycat_settings = { GC_MAINTENANCE = "restore", GC_RESTORE_URL = "https://cellar.example.test/archive.gcbkp?X-Amz-Signature=test" }
  }
  expect_failures = [var.greycat_settings]
}

run "greycat_test_setting_refused" {
  command = plan
  variables {
    greycat_settings = { GC_TEST_LOCK_RETRY_SECONDS = "1" }
  }
  expect_failures = [var.greycat_settings]
}

run "lock_setting_refused" {
  command = plan
  variables {
    program_settings = { LOCK_INSTANCE = "other" }
  }
  expect_failures = [var.program_settings]
}

run "program_test_setting_refused" {
  command = plan
  variables {
    program_settings = { SENSORS_TEST_CLOCK = "1" }
  }
  expect_failures = [var.program_settings]
}

run "greycat_unchecked_archive_refused" {
  command = plan
  variables {
    greycat_settings = { GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM = "1" }
  }
  expect_failures = [var.greycat_settings]
}

run "no_account" {
  command = plan
  variables {
    accounts = {}
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.greycat.environment), "PROGRAM_ACCOUNTS") && length(random_password.account) == 0 && output.account_passwords == {}
    error_message = "Without accounts, only the admin account exists."
  }
}

run "backups" {
  command = plan
  variables {
    backup             = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
    force_destroy_data = true
  }
  assert {
    condition     = clevercloud_linux.greycat.environment["BACKUP_INTERVAL_HOURS"] == "6"
    error_message = "GreyCat makes an archive every interval_hours."
  }
  assert {
    condition     = length(clevercloud_linux.backup) == 1 && length(clevercloud_linux.backup[0].vhosts) == 0 && clevercloud_linux.backup[0].environment["CC_FS_BUCKET"] == clevercloud_linux.greycat.environment["CC_FS_BUCKET"]
    error_message = "The backup application mounts the same FS Bucket, without public domain."
  }
  assert {
    condition     = toset(clevercloud_linux.backup[0].dependencies) == toset(["bucket_00000000-0000-0000-0000-000000000007", "cellar_00000000-0000-0000-0000-000000000009"])
    error_message = "The backup application is linked to the FS Bucket and to its Cellar add-on."
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["RESTIC_REPOSITORY"] == "s3:https://cellar-c2.services.clever-cloud.com/greycat-backup-a1b2c3/restic"
    error_message = "One restic repository per installation, in its own Cellar add-on."
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_KEEP_DAILY"] == "7" && clevercloud_linux.backup[0].environment["BACKUP_MAX_AGE_HOURS"] == "18" && clevercloud_linux.backup[0].environment["RESTIC_VERSION"] == "0.20.0"
    error_message = "The retention, the alert and the restic release reach the backup application."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.greycat.environment) : k if startswith(k, "RESTIC_") || startswith(k, "CELLAR")]) == 0 && !contains(clevercloud_linux.greycat.dependencies, "cellar_00000000-0000-0000-0000-000000000009")
    error_message = "GreyCat never holds the restic password or the Cellar keys."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.backup[0].environment) : k if startswith(k, "GC_") || startswith(k, "GREYCAT_") || startswith(k, "PROGRAM_")]) == 0 && length(clevercloud_linux.backup[0].networkgroups == null ? [] : clevercloud_linux.backup[0].networkgroups) == 0
    error_message = "The backup application holds no GreyCat account and does not join the Network Group."
  }
  assert {
    condition     = alltrue([for g in [terraform_data.data_guard, terraform_data.applications_guard, terraform_data.backup_guard[0], terraform_data.backup_application_guard[0]] : g.input == "true"])
    error_message = "force_destroy_data reaches every guard."
  }
  assert {
    condition     = terraform_data.backup_bucket_emptying[0].input.force_destroy == "true" && terraform_data.backup_bucket_emptying[0].input.bucket == "greycat-backup-a1b2c3"
    error_message = "On destroy, the backup bucket is emptied when force_destroy_data is true: Cellar refuses to delete a bucket that holds data."
  }
  # OpenTofu copies input to output and shows output in clear: the key secret waits in triggers_replace, kept sensitive
  # (tests/test_values_in_plans.py runs the step).
  assert {
    condition     = !contains(keys(terraform_data.backup_bucket_emptying[0].input), "key_secret") && contains(keys(terraform_data.backup_bucket_emptying[0].triggers_replace), "key_secret")
    error_message = "The key secret of the backup bucket is never in the input of the emptying step."
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_DESTINATION"] == "cellar" && clevercloud_linux.backup[0].environment["BACKUP_COMPRESSION"] == "auto"
    error_message = "Without backup.repository, restic writes to the Cellar add-on of the module, with the compression auto by default."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.backup[0].environment) : k if startswith(k, "BACKUP_S3_")]) == 0
    error_message = "The keys of the Cellar add-on come from its link alone."
  }
  assert {
    condition     = output.restic_repository == clevercloud_linux.backup[0].environment["RESTIC_REPOSITORY"] && output.restic_password == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "The outputs give the address of the restic repository and its generated password."
  }
}

run "backups_to_an_s3_bucket_of_the_installation" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", prefix = "installation/restic", region = "eu-west-1" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  assert {
    condition     = length(clevercloud_cellar.backup) == 0 && length(clevercloud_cellar_bucket.backup) == 0
    error_message = "With backup.repository, the module creates no Cellar add-on and no bucket."
  }
  assert {
    condition     = length(terraform_data.backup_guard) == 0 && length(terraform_data.backup_application_guard) == 0 && length(terraform_data.backup_bucket_emptying) == 0
    error_message = "A bucket of the installation is never emptied, and no guard of a Cellar add-on applies."
  }
  assert {
    condition     = clevercloud_linux.backup[0].dependencies == toset(["bucket_00000000-0000-0000-0000-000000000007"])
    error_message = "The backup application is linked to the FS Bucket alone."
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["RESTIC_REPOSITORY"] == "s3:https://s3.example.test/greycat-backups/installation/restic" && output.restic_repository == "s3:https://s3.example.test/greycat-backups/installation/restic"
    error_message = "The restic repository is in the bucket and prefix of backup.repository."
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_DESTINATION"] == "s3" && clevercloud_linux.backup[0].environment["BACKUP_S3_REGION"] == "eu-west-1"
    error_message = "The backup application knows that the keys come from the module variables, and the region."
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_S3_KEY_ID"] == "test-s3-key-id" && clevercloud_linux.backup[0].environment["BACKUP_S3_KEY_SECRET"] == "test-s3-key-secret"
    error_message = "The keys of backup.repository reach the backup application."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.greycat.environment) : k if startswith(k, "RESTIC_") || startswith(k, "BACKUP_S3_")]) == 0
    error_message = "GreyCat never holds the S3 keys or the restic password."
  }
}

run "backups_in_the_folder_of_the_installation_by_default" {
  command = plan
  variables {
    name = "second"
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test:9000", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["RESTIC_REPOSITORY"] == "s3:https://s3.example.test:9000/greycat-backups/second" && !contains(keys(clevercloud_linux.backup[0].environment), "BACKUP_S3_REGION")
    error_message = "Without a prefix, the restic repository is in the folder named after the installation, never shared by chance; without a region, none is set."
  }
}

run "password_of_an_existing_repository" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
    backup_repository_password   = "test-existing-restic-password"
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["RESTIC_PASSWORD"] == "test-existing-restic-password" && output.restic_password == "test-existing-restic-password"
    error_message = "A given password opens an existing repository, and the output gives it back."
  }
}

run "compression_max" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, compression = "max" }
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_COMPRESSION"] == "max"
    error_message = "The compression max reaches the backup application."
  }
}

run "compression_off" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, compression = "off" }
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_COMPRESSION"] == "off"
    error_message = "The compression off reaches the backup application."
  }
}

run "unknown_compression_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, compression = "fastest" }
  }
  expect_failures = [var.backup]
}

run "plain_http_endpoint_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "http://s3.example.test", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "endpoint_with_a_path_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test/greycat-backups", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "bad_bucket_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "Greycat_Backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "prefix_out_of_the_bucket_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", prefix = "restic/../other" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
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

run "port_above_65535_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test:99999", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "port_zero_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test:0", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "highest_port_accepted" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test:65535", bucket = "greycat.backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test:65535/greycat.backups/greycat"
    error_message = "Port 65535 and a bucket name with single dots are accepted."
  }
}

run "bucket_with_two_dots_in_a_row_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat..backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "bucket_shaped_like_an_ip_address_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "192.168.5.4" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "empty_s3_key_refused" {
  # An exported but empty TF_VAR_backup_repository_key_id: refused at plan, not at the start of the backup application.
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = ""
    backup_repository_key_secret = "test-s3-key-secret\n"
  }
  expect_failures = [var.backup_repository_key_id, var.backup_repository_key_secret]
}

run "s3_keys_without_bucket_refused" {
  command = plan
  variables {
    backup                       = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup_repository_key_id, var.backup_repository_key_secret]
}

run "restic_password_without_backups_refused" {
  command = plan
  variables {
    backup_repository_password = "test-existing-restic-password"
  }
  expect_failures = [var.backup_repository_password]
}

run "restic_password_with_the_cellar_add_on_refused" {
  # The Cellar add-on of the module is always new: a password copied from another installation never encrypts it.
  command = plan
  variables {
    backup                     = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
    backup_repository_password = "test-existing-restic-password"
  }
  expect_failures = [var.backup_repository_password]
}

run "empty_restic_password_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
    backup_repository_password   = ""
  }
  expect_failures = [var.backup_repository_password]
}

run "endpoint_in_upper_case_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://S3.example.test", bucket = "greycat-backups" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "empty_prefix_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", prefix = "" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "bad_region_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18
      repository     = { endpoint = "https://s3.example.test", bucket = "greycat-backups", region = "eu west 1" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
  }
  expect_failures = [var.backup]
}

run "program_repository_without_commit_refused" {
  command = plan
  variables {
    program = { repository = "https://git.example.test/program.git" }
  }
  expect_failures = [var.program]
}

run "program_over_file_refused" {
  command = plan
  variables {
    program = { repository = "file:///tmp/program", commit = "0123456789abcdef0123456789abcdef01234567" }
  }
  expect_failures = [var.program]
}

run "program_folder_out_of_its_repository_refused" {
  command = plan
  variables {
    program = { folder = "examples/../../etc" }
  }
  expect_failures = [var.program]
}

run "program_at_the_root_of_this_repository_refused" {
  command = plan
  variables {
    program = { folder = "." }
  }
  expect_failures = [var.program]
}

run "program_in_deploy_refused" {
  command = plan
  variables {
    program = { folder = "deploy/linux" }
  }
  expect_failures = [var.program]
}

run "program_in_a_folder_of_the_repository_refused" {
  command = plan
  variables {
    program = { folder = "docs/examples" }
  }
  expect_failures = [var.program]
}

run "code_repository_with_credentials_refused" {
  # A token in the address would reach the state, the plan and the applications in clear.
  command = plan
  variables {
    code = { repository = "https://reader:test-read-token@git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567" }
  }
  expect_failures = [var.code]
}

run "code_repository_with_an_at_sign_in_its_path_accepted" {
  command = plan
  variables {
    code = { repository = "https://git.example.test/team@lab/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567" }
  }
  assert {
    condition     = clevercloud_linux.greycat.deployment.repository == "https://git.example.test/team@lab/greycat-clever-cloud.git"
    error_message = "Only an @ before the host names credentials."
  }
}

run "store_setting_refused" {
  command = plan
  variables {
    greycat_settings = { GC_STORE_DIR = "/tmp/gcdata" }
  }
  expect_failures = [var.greycat_settings]
}

run "password_setting_refused" {
  command = plan
  variables {
    greycat_settings = { GC_SENSOR_PASSWORD = "" }
  }
  expect_failures = [var.greycat_settings]
}

run "admin_role_setting_refused" {
  command = plan
  variables {
    greycat_settings = { GC_ADMIN_ROLE = "admin" }
  }
  expect_failures = [var.greycat_settings]
}

run "program_setting_named_like_a_declaration_refused" {
  command = plan
  variables {
    program_settings = { PROJECT_ADMIN_ROLE = "admin" }
  }
  expect_failures = [var.program_settings]
}

run "program_setting_with_a_reserved_prefix_refused" {
  command = plan
  variables {
    program_settings = { GC_THING = "1" }
  }
  expect_failures = [var.program_settings]
}

run "admin_account_refused" {
  command = plan
  variables {
    accounts = { sensor = "sensor", admin = "admin" }
  }
  expect_failures = [var.accounts]
}

# GC_WARM_UP_PASSWORD is the password of the warm-up in the launcher: no account may take it.
run "warm_up_account_refused" {
  command = plan
  variables {
    accounts = { sensor = "sensor", warm_up = "sensor" }
  }
  expect_failures = [var.accounts]
}

run "bad_account_name_refused" {
  command = plan
  variables {
    accounts = { "Sensor-1" = "sensor" }
  }
  expect_failures = [var.accounts]
}

run "bad_role_name_refused" {
  command = plan
  variables {
    accounts = { sensor = "--url=http://elsewhere" }
  }
  expect_failures = [var.accounts]
}

run "bad_start_check_refused" {
  command = plan
  variables {
    start_check = "--url=http://elsewhere"
  }
  expect_failures = [var.start_check]
}

run "backup_alert_shorter_than_interval_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 0, keep_monthly = 0, check_interval_hours = 24, max_age_hours = 6 }
  }
  expect_failures = [var.backup]
}

run "bare_code_token_refused" {
  command = plan
  variables {
    code = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", authentication = "test-read-token-without-account" }
  }
  expect_failures = [var.code]
}

run "empty_signers_refused" {
  command = plan
  variables {
    signers = " "
  }
  expect_failures = [var.signers]
}

# The lock of the launcher reads LOCK_ settings: launcher.prefixes refuses this prefix too.
run "lock_prefix_of_the_launcher_refused" {
  command = plan
  variables {
    launcher = { prefixes = ["LOCK_"] }
  }
  expect_failures = [var.launcher]
}

run "bad_region_code_refused" {
  command = plan
  variables {
    region = "Paris"
  }
  expect_failures = [var.region]
}

run "bad_greycat_flavor_refused" {
  command = plan
  variables {
    greycat_flavor = "medium"
  }
  expect_failures = [var.greycat_flavor]
}

run "bad_greycat_build_flavor_refused" {
  command = plan
  variables {
    greycat_build_flavor = "xs"
  }
  expect_failures = [var.greycat_build_flavor]
}

run "bad_backup_flavor_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, flavor = "1XL" }
  }
  expect_failures = [var.backup]
}

run "every_instance_size_accepted" {
  command = plan
  variables {
    greycat_flavor       = "2XL"
    greycat_build_flavor = "pico"
    backup               = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, flavor = "XL" }
  }
  assert {
    condition     = clevercloud_linux.greycat.smallest_flavor == "2XL" && clevercloud_linux.greycat.build_flavor == "pico" && clevercloud_linux.backup[0].smallest_flavor == "XL"
    error_message = "The sizes of the platform pass the validations."
  }
}

run "send_timeout_reaches_the_backup_application" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, send_timeout_hours = 12 }
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_SEND_TIMEOUT_HOURS"] == "12"
    error_message = "backup.send_timeout_hours reaches the backup application."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.greycat.environment), "BACKUP_SEND_TIMEOUT_HOURS")
    error_message = "The bound of the send serves the backup application alone."
  }
}

run "send_timeout_defaults_to_six_hours" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["BACKUP_SEND_TIMEOUT_HOURS"] == "6"
    error_message = "The send of an archive is stopped after 6 hours by default."
  }
}

run "send_timeout_above_a_week_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, send_timeout_hours = 169 }
  }
  expect_failures = [var.backup]
}

run "send_timeout_not_whole_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, send_timeout_hours = 0.5 }
  }
  expect_failures = [var.backup]
}

run "send_timeout_of_zero_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18, send_timeout_hours = 0 }
  }
  expect_failures = [var.backup]
}

# network_group is object({ id = optional(string) }): an object without its id, written out, creates a group as {}
# does. Every module of GreyCat reads the same value the same way.
run "network_group_without_an_id_creates_one" {
  command = plan
  variables {
    network_group = { id = null }
  }
  assert {
    condition     = length(module.network_group) == 1 && output.network_group == module.network_group[0].id
    error_message = "network_group = { id = null } creates the group of the installation, as {} does."
  }
}

# A root configuration passes its own restic_release, null unless set: null takes the release of the module.
run "restic_release_null_takes_the_default" {
  command = plan
  variables {
    backup         = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
    restic_release = null
  }
  assert {
    condition     = clevercloud_linux.backup[0].environment["RESTIC_VERSION"] == "0.20.0" && clevercloud_linux.backup[0].environment["RESTIC_SHA256"] == "0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7"
    error_message = "A null restic_release installs the release of the module."
  }
}

run "program_output_names_what_is_deployed" {
  command = plan
  assert {
    condition     = output.program == { repository = "file:///tmp/greycat-clever-cloud", commit = "0123456789abcdef0123456789abcdef01234567", folder = "examples/hello" }
    error_message = "A program of this repository is this repository at the commit deployed."
  }
}
