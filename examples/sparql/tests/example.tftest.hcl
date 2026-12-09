# Tests of the root configuration with simulated providers: nothing is created and no API is called.
# Values are fake test values, not secrets. The reader password is "fake": a longer value would match the password rule
# of gitleaks for HCL files, and no line of this repository is exempt from the secret scan.

mock_provider "clevercloud" {
  mock_resource "clevercloud_linux" {
    defaults = { id = "app_00000000-0000-0000-0000-000000000005" }
  }
  mock_resource "clevercloud_rust" {
    defaults = { id = "app_00000000-0000-0000-0000-000000000006" }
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
  target           = "linux"
  code = {
    repository = "https://git.example.test/greycat-clever-cloud.git"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
}

run "cke_refused" {
  command = plan
  variables {
    target = "cke"
  }
  expect_failures = [var.target]
}

run "without_automation_application" {
  command = plan
  assert {
    condition     = output.sparql_endpoint == "https://triplestore-a1b2c3.cleverapps.io/sparql" && !contains(keys(output.applications), "automate")
    error_message = "Without automate, the module deploys GreyCat and the bridge only."
  }
}

run "greycat_passwords_for_the_explorer" {
  command = plan
  assert {
    condition     = output.admin_password == "testgeneratedvalue0123456789abcdefghijklmnopqrstu" && output.greycat_url == null
    error_message = "The root module gives the admin password of GreyCat, for the Explorer; without public_domain, GreyCat has no public address."
  }
  assert {
    condition     = output.account_passwords["reader"] == "testgeneratedvalue0123456789abcdefghijklmnopqrstu" && !contains(keys(output.account_passwords), "automate")
    error_message = "The root module gives the password of each account of the triple store, automate only with the automation application."
  }
}

run "read_only_and_without_editor_by_default" {
  command = plan
  assert {
    condition     = output.writer_username == null && output.writer_password == null
    error_message = "Writes are off by default: no write client account on the bridge."
  }
  assert {
    condition     = jsonencode(module.sparql.program.accounts) == jsonencode({ reader = "reader" }) && jsonencode(keys(output.account_passwords)) == jsonencode(["reader"])
    error_message = "By default GreyCat gets the reader account alone: no writer and no editor."
  }
}

run "writer_username_opens_writes" {
  command = plan
  variables {
    writer_username = "writer"
  }
  assert {
    condition     = output.writer_username == "writer" && output.writer_password == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "writer_username reaches the bridge, which gives back the password of its write client account."
  }
  assert {
    condition     = jsonencode(module.sparql.program.accounts) == jsonencode({ reader = "reader", writer = "writer" }) && contains(keys(output.account_passwords), "writer")
    error_message = "With writes on, GreyCat gets its writer account and deploy/linux generates its password."
  }
}

run "editor_gets_every_right" {
  command = plan
  variables {
    editor = true
  }
  assert {
    condition     = jsonencode(module.sparql.program.accounts) == jsonencode({ editor = "full_admin", reader = "reader" }) && module.sparql.program.admin_role == "viewer"
    error_message = "editor = true gives GreyCat an editor account of role full_admin; admin stays viewer."
  }
  assert {
    condition     = output.account_passwords["editor"] == "testgeneratedvalue0123456789abcdefghijklmnopqrstu" && output.writer_password == null
    error_message = "The password of the editor account comes out through account_passwords; the bridge stays read-only."
  }
}

run "greycat_url_with_a_public_domain" {
  command = plan
  variables {
    public_domain = "greycat.example.test"
  }
  assert {
    condition     = output.greycat_url == "https://greycat.example.test"
    error_message = "With public_domain, the root module gives the public address of GreyCat."
  }
}

run "default_graph_of_the_bridge_is_the_union" {
  command = plan
  # With an empty default graph, the benchmark queries, which name no graph, would answer 0.
  assert {
    condition     = keys(local.bridge_settings) == ["BRIDGE_UNION_DEFAULT_GRAPH"] && local.bridge_settings["BRIDGE_UNION_DEFAULT_GRAPH"] == "1"
    error_message = "The bridge reads the union of the named graphs as its default graph, as in the reference benchmark."
  }
}

run "bridge_settings_join_the_default_graph" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_CORS_ORIGIN = "https://example.org" }
  }
  assert {
    condition     = jsonencode(local.bridge_settings) == jsonencode({ BRIDGE_CORS_ORIGIN = "https://example.org", BRIDGE_UNION_DEFAULT_GRAPH = "1" })
    error_message = "bridge_settings reach the bridge beside the union default graph of the example."
  }
}

run "bridge_settings_cannot_change_the_default_graph" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_UNION_DEFAULT_GRAPH = "0" }
  }
  expect_failures = [var.bridge_settings]
}

run "bridge_engine_without_a_benchmark_accepted" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_ENGINE = "greycat" }
  }
  assert {
    condition     = jsonencode(local.bridge_settings) == jsonencode({ BRIDGE_ENGINE = "greycat", BRIDGE_UNION_DEFAULT_GRAPH = "1" })
    error_message = "Without a benchmark, bridge_settings may set BRIDGE_ENGINE, which reaches the bridge."
  }
}

run "bridge_engine_with_a_benchmark_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_ENGINE = "greycat" }
    automate = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000010"
      cellar_bucket = "datasets"
      tasks         = ["benchmark"]
    }
    benchmark = {
      bridge_url   = "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
      queries_file = "eurovoc/benchmark_queries.json"
    }
    benchmark_password = "fake"
  }
  # /sparql would answer with the native engine, and the benchmark would compare it with itself.
  expect_failures = [var.bridge_settings]
}

run "bridge_reached_over_the_network_group" {
  command = plan
  assert {
    condition     = output.bridge_private_url == "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "The private address of the bridge is the output of the module."
  }
}

run "bridge_domain_reaches_the_module" {
  command = plan
  variables {
    bridge_domain = "sparql.example.test"
  }
  assert {
    condition     = output.bridge_url == "https://sparql.example.test"
    error_message = "bridge_domain passes through to the module."
  }
}

run "network_group_reaches_both_modules" {
  command = plan
  variables {
    network_group = { id = "ng_00000000-0000-0000-0000-000000000011" }
  }
  assert {
    condition     = output.network_group == "ng_00000000-0000-0000-0000-000000000011" && output.bridge_private_url == "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000011.cc-ng.cloud:8080"
    error_message = "An existing Network Group holds GreyCat and the bridge."
  }
}

run "without_network_group_refused" {
  command = plan
  variables {
    network_group = null
  }
  expect_failures = [var.network_group]
}

run "without_backup_by_default" {
  command = plan
  assert {
    condition     = output.restic_repository == null && output.restic_password == null && !contains(keys(output.applications), "backup")
    error_message = "Without backup, there is no backup application and no restic repository."
  }
  assert {
    condition     = output.program == { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", folder = "extensions/sparql/server" }
    error_message = "The root module names the program deployed: the engine of this repository at the commit deployed."
  }
}

run "backup_reaches_deploy_linux" {
  command = plan
  variables {
    backup = { interval_hours = 6, keep_daily = 7, keep_weekly = 4, keep_monthly = 6, check_interval_hours = 24, max_age_hours = 18 }
  }
  assert {
    condition     = output.applications.backup == "app_00000000-0000-0000-0000-000000000005" && output.restic_repository == "s3:https://cellar-c2.services.clever-cloud.com/triplestore-backup-a1b2c3/restic"
    error_message = "backup reaches deploy/linux, which creates the backup application and its Cellar add-on."
  }
  assert {
    condition     = output.restic_password == "testgeneratedvalue0123456789abcdefghijklmnopqrstu"
    error_message = "The root module returns the key of the restic repository."
  }
}

run "backup_with_every_field_reaches_deploy_linux" {
  command = plan
  # OpenTofu drops, without a message, a field that the type of the variable does not declare.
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
      repository           = { endpoint = "https://s3.example.test", bucket = "backups", prefix = "sparql/restic" }
    }
    backup_repository_key_id     = "test-s3-key-id"
    backup_repository_key_secret = "test-s3-key-secret"
    backup_repository_password   = "test-existing-restic-password"
    restic_release               = { version = "0.18.1", sha256 = "0000000000000000000000000000000000000000000000000000000000000001" }
  }
  assert {
    condition     = output.restic_repository == "s3:https://s3.example.test/backups/sparql/restic" && output.restic_password == "test-existing-restic-password"
    error_message = "backup.repository, its keys and the password of its repository reach deploy/linux."
  }
}

run "benchmark_on_another_address_than_the_bridge_refused" {
  command = plan
  variables {
    automate = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000010"
      cellar_bucket = "datasets"
      tasks         = ["benchmark"]
    }
    benchmark = {
      bridge_url   = "http://app-00000000-0000-0000-0000-000000000099.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
      queries_file = "eurovoc/benchmark_queries.json"
    }
    benchmark_password = "fake"
  }
  expect_failures = [terraform_data.benchmark_target]
}

run "benchmark_settings_reach_the_automation_application" {
  command = plan
  variables {
    automate = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000010"
      cellar_bucket = "datasets"
      tasks         = ["benchmark"]
      settings      = { BENCHMARK_RUNS = "24" }
    }
    benchmark = {
      bridge_url   = "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
      queries_file = "eurovoc/benchmark_queries.json"
      run          = "eurovoc-test"
      long         = true
    }
    benchmark_password = "fake"
  }
  assert {
    condition     = output.applications.automate == "app_00000000-0000-0000-0000-000000000005"
    error_message = "The automation application is deployed with the benchmark settings."
  }
  assert {
    condition     = local.benchmark_settings["BENCHMARK_TARGETS"] == "embedded=http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080/sparql;native=http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080/greycat/sparql"
    error_message = "Both architectures of the bridge are benchmarked over the Network Group."
  }
  assert {
    condition     = local.benchmark_settings["BENCHMARK_PRIVATE_SUFFIXES"] == ".cc-ng.cloud" && local.benchmark_settings["RESULTS_SUBFOLDER"] == "eurovoc-test" && local.benchmark_settings["BENCHMARK_LONG_QUERY"] == "1"
    error_message = "The benchmark declares the Network Group names as private, and carries its run name and the long queries."
  }
  assert {
    condition     = local.benchmark_settings["BENCHMARK_EMBEDDED_USER"] == "reader" && local.benchmark_settings["BENCHMARK_EMBEDDED_PASSWORD"] == "fake" && local.benchmark_settings["BENCHMARK_NATIVE_USER"] == "reader" && local.benchmark_settings["BENCHMARK_NATIVE_PASSWORD"] == "fake"
    error_message = "Both targets use the reader account."
  }
  assert {
    condition     = output.applications.automate != null && !contains(keys(local.benchmark_settings), "BENCHMARK_QUERIES_FILE")
    error_message = "The query file goes to the module as automate.benchmark_queries_file, never as a setting: the module puts it on the automation application."
  }
}

run "settings_reach_greycat" {
  command = plan
  variables {
    greycat_settings     = { GREYCAT_REQUEST_TTL = "300s" }
    triplestore_settings = { TRIPLESTORE_READ_WEIGHT_PERCENT = "8" }
  }
  assert {
    condition     = module.linux.greycat_settings == tomap({ GREYCAT_REQUEST_TTL = "300s" })
    error_message = "greycat_settings reach the GreyCat application."
  }
  assert {
    condition     = module.sparql.program.program_settings["TRIPLESTORE_READ_WEIGHT_PERCENT"] == "8"
    error_message = "triplestore_settings reach GreyCat through the program_settings of the extension, which deploy/linux receives."
  }
}

run "benchmark_with_a_missing_query_file_refused" {
  command = plan
  variables {
    automate = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000010"
      cellar_bucket = "datasets"
      tasks         = ["benchmark"]
    }
    benchmark = {
      bridge_url   = "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
      queries_file = "wikidata/benchmark_queries.json"
    }
    benchmark_password = "fake"
  }
  expect_failures = [var.benchmark]
}

run "benchmark_without_password_refused" {
  command = plan
  variables {
    automate = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000010"
      cellar_bucket = "datasets"
      tasks         = ["benchmark"]
    }
    benchmark = {
      bridge_url   = "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
      queries_file = "eurovoc/benchmark_queries.json"
    }
  }
  expect_failures = [var.benchmark]
}

run "benchmark_without_automate_refused" {
  command = plan
  variables {
    benchmark = {
      bridge_url   = "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
      queries_file = "eurovoc/benchmark_queries.json"
    }
    benchmark_password = "fake"
  }
  expect_failures = [var.benchmark]
}

run "benchmark_on_a_public_address_refused" {
  command = plan
  variables {
    automate = {
      cellar_id     = "cellar_00000000-0000-0000-0000-000000000010"
      cellar_bucket = "datasets"
      tasks         = ["benchmark"]
    }
    benchmark = {
      bridge_url   = "https://triplestore-a1b2c3.cleverapps.io"
      queries_file = "eurovoc/benchmark_queries.json"
    }
    benchmark_password = "fake"
  }
  expect_failures = [var.benchmark]
}

run "short_passphrase_refused" {
  command = plan
  variables {
    state_passphrase = "short"
  }
  expect_failures = [var.state_passphrase]
}
