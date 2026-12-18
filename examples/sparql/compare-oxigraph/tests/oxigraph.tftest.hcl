# Tests of the Oxigraph module with simulated providers: nothing is created and no API is called.
# Values below are fake test values, not secrets.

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
}

# stack.py source-commit: the commit of the checkout of the module, found in code.repository; stack.py signed-tag: the
# commit of the tag.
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

# Every run is a plan: the local-exec steps, which call Clever Cloud, never run in the tests.

variables {
  organisation  = "orga_00000000-0000-0000-0000-000000000001"
  clever_token  = "test-oauth-token"
  clever_secret = "test-oauth-secret"
  code = {
    repository = "file:///tmp/greycat-clever-cloud"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
}

run "defaults" {
  command = plan
  assert {
    condition     = clevercloud_linux.oxigraph.min_instance_count == 1 && clevercloud_linux.oxigraph.max_instance_count == 1
    error_message = "Oxigraph runs on one instance only."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.smallest_flavor == "XS" && clevercloud_linux.oxigraph.biggest_flavor == "XS" && clevercloud_linux.oxigraph.redirect_https
    error_message = "One XS instance, HTTPS only, by default."
  }
  assert {
    condition     = output.oxigraph_url == null && length(clevercloud_linux.oxigraph.vhosts) == 0
    error_message = "No public domain by default: the gate is reached inside the Network Group only."
  }
  assert {
    condition     = module.network_group[0].name == "oxigraph-network" && output.network_group == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "By default, the module creates a Network Group of this installation alone."
  }
  assert {
    condition     = one([for g in clevercloud_linux.oxigraph.networkgroups : "${g.networkgroup_id} ${g.fqdn}"]) == "ng_00000000-0000-0000-0000-000000000008 oxigraph.cc-ng.cloud"
    error_message = "The application joins the Network Group of the module."
  }
  assert {
    condition     = output.private_url == "http://app-00000000-0000-0000-0000-000000000005.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "Inside the Network Group, members reach the platform name of the application, on port 8080."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["CC_FS_BUCKET"] == "/examples/sparql/compare-oxigraph/data:bucket-00000000-0000-0000-0000-000000000004-fsbucket.services.clever-cloud.com"
    error_message = "The FS Bucket is mounted on data/ of the module folder, a path from the root of the repository, where run.sh and backup.sh check it."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["SCENARIO_ROLE"] == "oxigraph" && !contains(keys(clevercloud_linux.oxigraph.environment), "OXIGRAPH_STORE_DIR")
    error_message = "The scheduled job of the repository finds the role of the application; the scripts find the store on the mount."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.dependencies == toset(["bucket_00000000-0000-0000-0000-000000000004"])
    error_message = "Only the FS Bucket is linked without cellar."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_VERSION"] == "0.5.13" && clevercloud_linux.oxigraph.environment["OXIGRAPH_SHA256"] == "05f54af6d7ebd73888a600bcf25017ef304c51726428f6dae10d32e9185618be"
    error_message = "Oxigraph 0.5.13 and the checksum of its Linux x86_64 binary reach the application."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["RESTIC_VERSION"] == "0.20.0" && clevercloud_linux.oxigraph.environment["RESTIC_SHA256"] == "0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7"
    error_message = "restic_release reaches the application: prerun.sh has no restic release of its own."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_START_SECONDS"] == "120"
    error_message = "The start waits 120 s for Oxigraph by default."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_USER"] == "reader" && clevercloud_linux.oxigraph.environment["OXIGRAPH_PASSWORD"] == "testgeneratedvalue0123456789abc"
    error_message = "The gate asks for the generated password."
  }
  assert {
    condition     = random_password.gate.length == 32 && !random_password.gate.special && length(random_password.restic) == 0
    error_message = "The gate password is generated for this installation, and no backup password without backup."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_WRITABLE"] == "0" && clevercloud_linux.oxigraph.environment["OXIGRAPH_UNION_DEFAULT_GRAPH"] == "0" && clevercloud_linux.oxigraph.environment["OXIGRAPH_QUERY_PAGE"] == "0"
    error_message = "Read-only, the default graph of Oxigraph, and / answered by the gate, by default."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_INTERVAL_HOURS"] == "0" && length([for k in keys(clevercloud_linux.oxigraph.environment) : k if startswith(k, "OXIGRAPH_BACKUP_") || k == "RESTIC_PASSWORD"]) == 1
    error_message = "The backup is off by default, and its key does not reach the application."
  }
  assert {
    condition     = output.restic_password == null && output.restic_repository == null
    error_message = "No backup output without backup."
  }
  assert {
    condition     = length([for k in keys(clevercloud_linux.oxigraph.environment) : k if startswith(k, "OXIGRAPH_LOAD")]) == 0
    error_message = "Nothing is loaded by default."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.run_command == "./examples/sparql/compare-oxigraph/clevercloud/run.sh" && clevercloud_linux.oxigraph.hooks.pre_run == "./examples/sparql/compare-oxigraph/clevercloud/prerun.sh"
    error_message = "Every command is a path from the root of the repository, where the platform runs the pre-run hook (no APP_FOLDER: tests/test_layout.py)."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.deployment.commit == "0123456789abcdef0123456789abcdef01234567" && clevercloud_linux.oxigraph.deployment.repository == "file:///tmp/greycat-clever-cloud"
    error_message = "The reviewed commit code.commit is deployed, from code.repository."
  }
  assert {
    condition     = length(data.external.signed_tag) == 0 && data.external.source_commit.query.module == path.module
    error_message = "Without code.version, no tag is checked; the commit of the module code is looked for."
  }
  assert {
    condition     = clevercloud_fsbucket.oxigraph.name == "oxigraph-data"
    error_message = "One FS Bucket."
  }
  assert {
    condition     = terraform_data.data_guard.input == "false" && terraform_data.application_guard.input == "false"
    error_message = "destroy keeps the application and the store by default."
  }
}

run "public_access" {
  command = plan
  variables {
    public_access = true
  }
  assert {
    condition     = output.oxigraph_url == "https://oxigraph-a1b2c3.cleverapps.io" && one([for v in clevercloud_linux.oxigraph.vhosts : v.fqdn]) == "oxigraph-a1b2c3.cleverapps.io"
    error_message = "With public_access, the default domain is a cleverapps.io subdomain built from name."
  }
}

run "custom_domain" {
  command = plan
  variables {
    public_access   = true
    oxigraph_domain = "sparql.example.test"
  }
  assert {
    condition     = output.oxigraph_url == "https://sparql.example.test" && one([for v in clevercloud_linux.oxigraph.vhosts : v.fqdn]) == "sparql.example.test"
    error_message = "A custom domain is the address of the gate."
  }
}

run "existing_network_group" {
  command = plan
  variables {
    network_group = { id = "ng_00000000-0000-0000-0000-000000000006" }
  }
  assert {
    condition     = length(module.network_group) == 0 && one([for g in clevercloud_linux.oxigraph.networkgroups : g.networkgroup_id]) == "ng_00000000-0000-0000-0000-000000000006"
    error_message = "The application joins the Network Group given, and the module creates none."
  }
  assert {
    condition     = output.private_url == "http://app-00000000-0000-0000-0000-000000000005.m.ng-00000000-0000-0000-0000-000000000006.cc-ng.cloud:8080"
    error_message = "Members of the group given reach the gate on port 8080."
  }
}

run "no_network_group" {
  command = plan
  variables {
    network_group = null
    public_access = true
  }
  assert {
    condition     = length(module.network_group) == 0 && clevercloud_linux.oxigraph.networkgroups == null && output.private_url == null && output.network_group == null
    error_message = "network_group = null: no private network."
  }
}

run "settings" {
  command = plan
  variables {
    writable            = true
    union_default_graph = true
    query_page          = true
    username            = "sparql"
    oxigraph_flavor     = "M"
    start_seconds       = 600
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_WRITABLE"] == "1" && clevercloud_linux.oxigraph.environment["OXIGRAPH_UNION_DEFAULT_GRAPH"] == "1"
    error_message = "writable and union_default_graph reach the application."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_QUERY_PAGE"] == "1"
    error_message = "query_page reaches the application."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_USER"] == "sparql" && clevercloud_linux.oxigraph.smallest_flavor == "M"
    error_message = "username and oxigraph_flavor reach the application."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_START_SECONDS"] == "600"
    error_message = "start_seconds reaches the application."
  }
}

run "load_from_cellar" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    load = {
      sources = [
        { graph = "https://example.org/graph/one", source = "one/file.nt.gz" },
        { graph = "urn:example:two", source = "two/" },
      ]
    }
  }
  assert {
    condition     = jsondecode(clevercloud_linux.oxigraph.environment["OXIGRAPH_LOADS"]) == [{ graph = "https://example.org/graph/one", source = "one/file.nt.gz" }, { graph = "urn:example:two", source = "two/" }]
    error_message = "The loads reach the application as JSON."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_LOAD_BUCKET"] == "data-sets" && clevercloud_linux.oxigraph.environment["OXIGRAPH_OPTIMIZE_AFTER_LOAD"] == "1"
    error_message = "The bucket of the datasets, and the optimisation after a load, by default."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_LOAD_STEP_SECONDS"] == "21600"
    error_message = "Each oxigraph load and the optimisation stop after 6 hours, by default."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.dependencies == toset(["bucket_00000000-0000-0000-0000-000000000004", "cellar_00000000-0000-0000-0000-000000000007"])
    error_message = "The Cellar add-on is linked to the application."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_INTERVAL_HOURS"] == "0"
    error_message = "Loading does not turn the backup on."
  }
}

# A browser resends Basic credentials on cross-site requests: the query page is opened through a login proxy over the
# Network Group, never on a public address.
run "query_page_on_a_public_address_refused" {
  command = plan
  variables {
    query_page    = true
    public_access = true
  }
  expect_failures = [var.query_page]
}

# Writes made through the gate can be missing from the snapshot of a writable store, with no error.
run "backup_of_a_writable_store_refused" {
  command = plan
  variables {
    writable = true
    cellar   = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = {
      interval_hours       = 6
      keep_daily           = 3
      keep_weekly          = 4
      keep_monthly         = 0
      check_interval_hours = 168
      max_age_hours        = 12
    }
  }
  expect_failures = [var.writable]
}

run "backup_to_the_bucket_of_cellar" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = { interval_hours = 6, keep_daily = 3, keep_weekly = 4, keep_monthly = 0, check_interval_hours = 168, max_age_hours = 12 }
  }
  assert {
    condition = (
      clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_INTERVAL_HOURS"] == "6"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_MAX_AGE_HOURS"] == "12"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS"] == "168"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS"] == "6"
    )
    error_message = "The interval, the alert age, the check interval and the send timeout (6 hours by default) reach the application."
  }
  assert {
    condition = (
      clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_KEEP_DAILY"] == "3"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_KEEP_WEEKLY"] == "4"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_KEEP_MONTHLY"] == "0"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_COMPRESSION"] == "auto"
    )
    error_message = "The retention, and the compression (auto by default), reach the application."
  }
  assert {
    condition = (
      clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_DESTINATION"] == "cellar"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_BUCKET"] == "data-sets"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_PREFIX"] == "restic/oxigraph"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_HOST"] == "oxigraph"
    )
    error_message = "Without backup.repository, one repository per installation in the bucket of cellar, restic/<name>."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.oxigraph.environment), "RESTIC_REPOSITORY") && !contains(keys(clevercloud_linux.oxigraph.environment), "OXIGRAPH_BACKUP_S3_KEY_ID")
    error_message = "The keys of the bucket of cellar are those of the linked add-on: the module passes no other."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["RESTIC_PASSWORD"] == "testgeneratedvalue0123456789abc" && random_password.restic[0].length == 48
    error_message = "The generated repository key reaches the application."
  }
  assert {
    condition     = output.restic_repository == null
    error_message = "The module knows the Cellar add-on of cellar by its ID only: it cannot return the address of the repository."
  }
}

run "backup_to_an_s3_bucket_of_the_installation" {
  command = plan
  variables {
    backup = {
      interval_hours       = 24
      keep_daily           = 7
      keep_weekly          = 4
      keep_monthly         = 6
      check_interval_hours = 168
      max_age_hours        = 30
      send_timeout_hours   = 12
      compression          = "max"
      repository           = { endpoint = "https://s3.example.test", bucket = "backups", region = "eu-west-1" }
    }
    backup_repository_key_id     = "TESTKEYID"
    backup_repository_key_secret = "test-key-secret"
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_DESTINATION"] == "s3" && clevercloud_linux.oxigraph.environment["RESTIC_REPOSITORY"] == "s3:https://s3.example.test/backups/oxigraph"
    error_message = "backup.repository needs no cellar: the repository is in the bucket given, under name by default."
  }
  assert {
    condition = (
      clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_S3_KEY_ID"] == "TESTKEYID"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_S3_KEY_SECRET"] == "test-key-secret"
      && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_S3_REGION"] == "eu-west-1"
    )
    error_message = "The keys and the region of backup.repository reach the application."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS"] == "12" && clevercloud_linux.oxigraph.environment["OXIGRAPH_BACKUP_COMPRESSION"] == "max"
    error_message = "send_timeout_hours and compression reach the application."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.oxigraph.environment), "OXIGRAPH_BACKUP_BUCKET") && output.restic_repository == "s3:https://s3.example.test/backups/oxigraph"
    error_message = "The module returns the address of the repository in backup.repository."
  }
}

run "an_existing_repository_opens_with_its_password" {
  command = plan
  variables {
    backup = {
      interval_hours = 24, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 30
      repository     = { endpoint = "https://s3.example.test", bucket = "backups", prefix = "earlier/restic" }
    }
    backup_repository_key_id     = "TESTKEYID"
    backup_repository_key_secret = "test-key-secret"
    backup_repository_password   = "test-earlier-password"
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["RESTIC_PASSWORD"] == "test-earlier-password" && output.restic_password == "test-earlier-password"
    error_message = "backup_repository_password opens the repository that already exists."
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test/backups/earlier/restic"
    error_message = "backup.repository.prefix is the folder of the repository."
  }
}

run "a_repository_password_without_repository_refused" {
  command = plan
  variables {
    cellar                     = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup                     = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 12 }
    backup_repository_password = "test-earlier-password"
  }
  expect_failures = [var.backup_repository_password]
}

run "repository_keys_without_repository_refused" {
  command = plan
  variables {
    cellar                   = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup                   = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 12 }
    backup_repository_key_id = "TESTKEYID"
  }
  expect_failures = [var.backup_repository_key_id]
}

run "repository_without_its_keys_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 24, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 30
      repository     = { endpoint = "https://s3.example.test", bucket = "backups" }
    }
  }
  expect_failures = [var.backup_repository_key_id, var.backup_repository_key_secret]
}

run "plain_http_repository_refused" {
  command = plan
  variables {
    backup = {
      interval_hours = 24, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 30
      repository     = { endpoint = "http://s3.example.test", bucket = "backups" }
    }
    backup_repository_key_id     = "TESTKEYID"
    backup_repository_key_secret = "test-key-secret"
  }
  expect_failures = [var.backup]
}

run "backup_max_age_not_above_interval_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 6 }
  }
  expect_failures = [var.backup]
}

run "backup_that_keeps_nothing_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = { interval_hours = 6, keep_daily = 0, keep_weekly = 0, keep_monthly = 0, check_interval_hours = 168, max_age_hours = 12 }
  }
  expect_failures = [var.backup]
}

run "backup_interval_out_of_range_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = { interval_hours = 0, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 12 }
  }
  expect_failures = [var.backup]
}

run "send_timeout_out_of_range_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 12, send_timeout_hours = 169 }
  }
  expect_failures = [var.backup]
}

run "unknown_compression_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 12, compression = "fast" }
  }
  expect_failures = [var.backup]
}

run "load_without_cellar_refused" {
  command = plan
  variables {
    load = { sources = [{ graph = "https://example.org/g", source = "a.nt" }] }
  }
  expect_failures = [clevercloud_linux.oxigraph]
}

run "backup_without_cellar_or_repository_refused" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 12 }
  }
  expect_failures = [clevercloud_linux.oxigraph]
}

run "graph_that_is_not_an_iri_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    load   = { sources = [{ graph = "eurovoc", source = "a.nt" }] }
  }
  expect_failures = [var.load]
}

run "empty_load_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    load   = { sources = [] }
  }
  expect_failures = [var.load]
}

run "bad_cellar_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "Data Sets" }
  }
  expect_failures = [var.cellar]
}

run "release_other_than_0_5_refused" {
  command = plan
  variables {
    oxigraph_release = { version = "0.4.11", sha256 = "0000000000000000000000000000000000000000000000000000000000000000" }
  }
  expect_failures = [var.oxigraph_release]
}

run "restic_release_before_0_17_refused" {
  command = plan
  variables {
    restic_release = { version = "0.16.5", sha256 = "0000000000000000000000000000000000000000000000000000000000000000" }
  }
  expect_failures = [var.restic_release]
}

run "restic_release_reaches_the_application" {
  command = plan
  variables {
    restic_release = { version = "0.21.0", sha256 = "1111111111111111111111111111111111111111111111111111111111111111" }
  }
  assert {
    condition     = clevercloud_linux.oxigraph.environment["RESTIC_VERSION"] == "0.21.0" && clevercloud_linux.oxigraph.environment["RESTIC_SHA256"] == "1111111111111111111111111111111111111111111111111111111111111111"
    error_message = "restic_release reaches the application."
  }
}

run "bad_username_refused" {
  command = plan
  variables {
    username = "Reader:x"
  }
  expect_failures = [var.username]
}

run "bad_flavor_refused" {
  command = plan
  variables {
    oxigraph_flavor = "medium"
  }
  expect_failures = [var.oxigraph_flavor]
}

run "bad_region_refused" {
  command = plan
  variables {
    region = "Paris"
  }
  expect_failures = [var.region]
}

run "start_seconds_out_of_range_refused" {
  command = plan
  variables {
    start_seconds = 5
  }
  expect_failures = [var.start_seconds]
}

run "bad_network_group_refused" {
  command = plan
  variables {
    network_group = { id = "group" }
  }
  expect_failures = [var.network_group]
}

run "source_that_is_not_a_git_address_refused" {
  command = plan
  variables {
    code = { repository = "/tmp/greycat-clever-cloud", commit = "0123456789abcdef0123456789abcdef01234567" }
  }
  expect_failures = [var.code]
}

run "credentials_in_the_address_of_the_repository_refused" {
  command = plan
  variables {
    code = { repository = "https://reader:test-read-token@git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567" }
  }
  expect_failures = [var.code]
}

run "the_commit_of_the_module_code_is_deployed" {
  command = plan
  variables {
    code = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "fedcba9876543210fedcba9876543210fedcba98", authentication = "reader:test-read-token" }
  }
  override_data {
    target = data.external.source_commit
    values = { result = { commit = "fedcba9876543210fedcba9876543210fedcba98" } }
  }
  assert {
    condition     = clevercloud_linux.oxigraph.deployment.commit == "fedcba9876543210fedcba9876543210fedcba98" && clevercloud_linux.oxigraph.deployment.repository == "https://git.example.test/greycat-clever-cloud.git"
    error_message = "The commit given is deployed as it is: the head of a branch of code.repository is never read."
  }
  assert {
    condition     = data.external.source_commit.query.repository == "https://git.example.test/greycat-clever-cloud.git" && data.external.source_commit.query.authentication == "reader:test-read-token"
    error_message = "stack.py source-commit looks for the commit of the module in code.repository, with code.authentication."
  }
  assert {
    condition     = clevercloud_linux.oxigraph.deployment.authentication_basic == "reader:test-read-token"
    error_message = "Clever Cloud fetches code.repository with code.authentication."
  }
}

run "a_commit_other_than_the_module_code_refused" {
  command = plan
  variables {
    code = { repository = "file:///tmp/greycat-clever-cloud", commit = "fedcba9876543210fedcba9876543210fedcba98" }
  }
  expect_failures = [data.external.source_commit]
}

run "short_source_commit_refused" {
  command = plan
  variables {
    code = { repository = "file:///tmp/greycat-clever-cloud", commit = "fedcba98" }
  }
  expect_failures = [var.code]
}

run "bad_authentication_refused" {
  command = plan
  variables {
    code = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", authentication = "test-read-token" }
  }
  expect_failures = [var.code]
}

run "signed_tag_checked" {
  command = plan
  variables {
    code    = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", version = "v1.0.0", authentication = "reader:test-read-token" }
    signers = "test@example.test namespaces=\"git\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestTestTestTestTestTestTestTestTestTestTest"
  }
  assert {
    condition     = data.external.signed_tag[0].query.repository == "https://git.example.test/greycat-clever-cloud.git" && data.external.signed_tag[0].query.version == "v1.0.0" && data.external.signed_tag[0].query.commit == "0123456789abcdef0123456789abcdef01234567" && data.external.signed_tag[0].query.authentication == "reader:test-read-token"
    error_message = "With code.version, its signed tag is checked in code.repository against code.commit."
  }
  assert {
    condition     = startswith(data.external.signed_tag[0].query.signers, "test@example.test ")
    error_message = "The tag is checked against the keys of signers."
  }
}

run "signed_tag_without_signers_refused" {
  command = plan
  variables {
    code = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", version = "v1.0.0" }
  }
  expect_failures = [data.external.signed_tag]
}

run "bad_tag_name_refused" {
  command = plan
  variables {
    code    = { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", version = "v1/../main" }
    signers = "test@example.test namespaces=\"git\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestTestTestTestTestTestTestTestTestTestTest"
  }
  expect_failures = [var.code]
}

run "empty_signers_refused" {
  command = plan
  variables {
    signers = "  "
  }
  expect_failures = [var.signers]
}

run "force_destroy_data_reaches_the_guard" {
  command = plan
  variables {
    force_destroy_data = true
  }
  assert {
    condition     = terraform_data.data_guard.input == "true" && terraform_data.application_guard.input == "true"
    error_message = "force_destroy_data reaches both guards, and lets destroy delete the application and the store."
  }
  assert {
    condition     = length(terraform_data.cellar_bucket_emptying) == 0
    error_message = "Without cellar_keys, destroy never touches a bucket."
  }
}

run "an_installation_bucket_is_emptied_on_destroy_with_the_option" {
  command = plan
  variables {
    cellar             = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "oxigraph-a1b2c3" }
    cellar_keys        = { host = "cellar-c2.services.clever-cloud.com", key_id = "TESTKEYID", key_secret = "test-key-secret" }
    backup             = { interval_hours = 24, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 168, max_age_hours = 48 }
    force_destroy_data = true
  }
  assert {
    condition     = terraform_data.cellar_bucket_emptying[0].input.bucket == "oxigraph-a1b2c3" && terraform_data.cellar_bucket_emptying[0].input.force_destroy == "true" && terraform_data.cellar_bucket_emptying[0].input.host == "cellar-c2.services.clever-cloud.com"
    error_message = "On destroy, the bucket of the installation is emptied when force_destroy_data is true: Cellar refuses to delete a bucket that holds data."
  }
  # OpenTofu copies input to output and shows output in clear: the key secret waits in triggers_replace, kept sensitive.
  assert {
    condition     = !contains(keys(terraform_data.cellar_bucket_emptying[0].input), "key_secret") && terraform_data.cellar_bucket_emptying[0].triggers_replace.key_secret == "test-key-secret"
    error_message = "The key secret of the bucket is never in the input of the emptying step."
  }
}

run "an_installation_bucket_is_kept_without_the_option" {
  command = plan
  variables {
    cellar      = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "oxigraph-a1b2c3" }
    cellar_keys = { host = "cellar-c2.services.clever-cloud.com", key_id = "TESTKEYID", key_secret = "test-key-secret" }
  }
  assert {
    condition     = terraform_data.cellar_bucket_emptying[0].input.force_destroy == "false"
    error_message = "Without force_destroy_data, the emptying step deletes nothing."
  }
}

run "load_step_out_of_range_refused" {
  command = plan
  variables {
    cellar = { id = "cellar_00000000-0000-0000-0000-000000000007", bucket = "data-sets" }
    load   = { sources = [{ graph = "urn:example:one", source = "one.nt" }], step_hours = 0 }
  }
  expect_failures = [var.load]
}

run "cellar_keys_without_cellar_refused" {
  command = plan
  variables {
    cellar_keys = { host = "cellar-c2.services.clever-cloud.com", key_id = "TESTKEYID", key_secret = "test-key-secret" }
  }
  expect_failures = [var.cellar_keys]
}
