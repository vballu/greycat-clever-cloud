# Tests of the module with simulated providers: nothing is created and no API is called.
# Every run is a plan: the local-exec steps, which call Clever Cloud, never run in the tests.
# Values below are fake test values, not secrets.

mock_provider "clevercloud" {
  mock_resource "clevercloud_linux" {
    defaults = { id = "app_00000000-0000-0000-0000-000000000005" }
  }
  mock_resource "clevercloud_rust" {
    defaults = { id = "app_00000000-0000-0000-0000-000000000006" }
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
  name          = "triplestore"
  code = {
    repository = "file:///tmp/greycat-clever-cloud"
    commit     = "0123456789abcdef0123456789abcdef01234567"
  }
  greycat_private_url = "http://app-00000000-0000-0000-0000-000000000004.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
  network_group       = "ng_00000000-0000-0000-0000-000000000008"
  account_passwords = {
    reader   = "test-reader-password-0123456789abcdef"
    writer   = "test-writer-password-0123456789abcdef"
    automate = "test-automate-password-0123456789abcd"
    editor   = "test-editor-password-0123456789abcdef"
  }
}

run "defaults" {
  command = plan

  assert {
    condition     = output.program.folder == "extensions/sparql/server" && jsonencode(output.program.accounts) == jsonencode({ reader = "reader" })
    error_message = "The program is the triple store, with the reader account alone while writes and the automation application are off."
  }
  assert {
    condition     = output.program.admin_role == "viewer" && output.program.start_check == "load_api::missing_registrations"
    error_message = "The admin role and the start check are those of hooks/project.sh."
  }
  assert {
    condition     = jsonencode(output.program.launcher.prefixes) == jsonencode(["TRIPLESTORE_"]) && length(output.program.launcher.ceilings) == 14 && length(output.program.launcher.ranges) == 3 && length(output.program.launcher.settings) == 0
    error_message = "The prefix, the fourteen ceilings and the three ranges of hooks/project.sh reach the launcher; GC_BACKUPS_MAX is deploy/linux's own."
  }
  assert {
    condition     = contains(output.program.launcher.ceilings, "TRIPLESTORE_READ_WEIGHT_PERCENT") && contains(output.program.launcher.ranges, "TRIPLESTORE_IRI_MAX_BYTES:256:16384")
    error_message = "The ceilings and the ranges are read word by word, across the line breaks of hooks/project.sh."
  }
  assert {
    condition     = output.program.launcher.build_hook == "hooks/generate_tests.sh" && output.program.launcher.files_on_store == false
    error_message = "The build hook writes the arithmetic table; files/ stays outside the storage."
  }
  assert {
    condition     = jsonencode(output.program.launcher.warm_up) == jsonencode({ account = "reader", arguments = "true,null,null", file = "hooks/warmup.txt", function = "sparql_api::query" })
    error_message = "The warm-up of hooks/project.sh reaches the launcher."
  }
  assert {
    condition     = length(output.program.program_settings) == 0
    error_message = "No engine setting by default."
  }
  assert {
    condition     = clevercloud_rust.bridge.min_instance_count == 1 && clevercloud_rust.bridge.max_instance_count == 1 && clevercloud_rust.bridge.smallest_flavor == clevercloud_rust.bridge.biggest_flavor
    error_message = "The bridge runs on one instance, one size."
  }
  assert {
    condition     = !contains(keys(clevercloud_rust.bridge.environment), "CC_HEALTH_CHECK_PATH")
    error_message = "The bridge is checked on GET /: /health would fail its deployment while GreyCat does not answer."
  }
  assert {
    condition     = clevercloud_rust.bridge.deployment.repository == "file:///tmp/greycat-clever-cloud" && clevercloud_rust.bridge.deployment.commit == "0123456789abcdef0123456789abcdef01234567"
    error_message = "The bridge builds from this repository at the commit deployed."
  }
  assert {
    condition     = clevercloud_rust.bridge.app_folder == "extensions/sparql/bridge" && clevercloud_rust.bridge.bin == "oxigraph-bridge"
    error_message = "The platform compiles and starts the bridge of the extension."
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["GREYCAT_URL"] == var.greycat_private_url
    error_message = "The bridge reaches GreyCat at its private address."
  }
  assert {
    condition     = one([for g in clevercloud_rust.bridge.networkgroups : g.networkgroup_id]) == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "The bridge joins the Network Group of GreyCat."
  }
  assert {
    condition     = clevercloud_rust.bridge.build_flavor == null && clevercloud_rust.bridge.environment["SCENARIO_BUILD_FLAVOR"] == "M"
    error_message = "The bridge builds on its own instance size by default, and its environment names that size."
  }
  assert {
    condition     = clevercloud_rust.bridge.redirect_https && one(clevercloud_rust.bridge.vhosts).fqdn == "triplestore-a1b2c3.cleverapps.io"
    error_message = "The bridge answers over HTTPS on a cleverapps.io subdomain by default."
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["BRIDGE_PUBLIC_URL"] == "https://triplestore-a1b2c3.cleverapps.io/sparql" && clevercloud_rust.bridge.environment["BRIDGE_TRUSTED_PROXIES"] == "1" && clevercloud_rust.bridge.environment["BRIDGE_LISTEN_ADDRESS"] == "0.0.0.0"
    error_message = "The bridge knows its address, its load balancer and its interface."
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["GREYCAT_USER"] == "reader" && clevercloud_rust.bridge.environment["GREYCAT_PASSWORD"] == "test-reader-password-0123456789abcdef"
    error_message = "The bridge reads with the reader account, with the password that deploy/linux generated for it."
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["SPARQL_USER"] == "reader" && length([for k in keys(clevercloud_rust.bridge.environment) : k if contains(["GREYCAT_WRITE_USER", "GREYCAT_WRITE_PASSWORD", "SPARQL_WRITE_USER", "SPARQL_WRITE_PASSWORD"], k)]) == 0
    error_message = "Writes are closed by default: one client account, which reads, and no write account on the bridge."
  }
  assert {
    condition     = length(random_password.sparql_writer) == 0 && output.writer_password == null
    error_message = "Writes are closed by default: no writer password is generated."
  }
  assert {
    condition     = random_password.sparql_reader.length == 48 && !random_password.sparql_reader.special
    error_message = "Generated passwords: 48 letters and digits."
  }
  assert {
    condition     = clevercloud_rust.bridge.rustup_channel == "1.100.0"
    error_message = "The Rust release of the bridge is pinned."
  }
  assert {
    condition     = length(clevercloud_linux.automate) == 0 && jsonencode(output.applications) == jsonencode({ bridge = "app_00000000-0000-0000-0000-000000000006" })
    error_message = "The automation application is off by default."
  }
  assert {
    condition     = output.bridge_private_url == "http://app-00000000-0000-0000-0000-000000000006.m.ng-00000000-0000-0000-0000-000000000008.cc-ng.cloud:8080"
    error_message = "The bridge is reached inside the Network Group at the platform name of its application, on the port of the platform."
  }
  assert {
    condition     = output.sparql_endpoint == "https://triplestore-a1b2c3.cleverapps.io/sparql"
    error_message = "The endpoint is /sparql of the bridge."
  }
}

run "writes_on" {
  command = plan
  variables {
    writer_username = "writer"
  }
  assert {
    condition     = jsonencode(output.program.accounts) == jsonencode({ reader = "reader", writer = "writer" })
    error_message = "GreyCat gets its writer account once writes are on, with the role of its name."
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["GREYCAT_WRITE_USER"] == "writer" && clevercloud_rust.bridge.environment["GREYCAT_WRITE_PASSWORD"] == "test-writer-password-0123456789abcdef"
    error_message = "The bridge writes with the writer account, with the password that deploy/linux generated for it."
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["SPARQL_WRITE_USER"] == "writer" && length(clevercloud_rust.bridge.environment["SPARQL_WRITE_PASSWORD"]) >= 32
    error_message = "A second client account writes."
  }
}

run "a_missing_account_password_refused" {
  command = plan
  variables {
    writer_username   = "writer"
    account_passwords = { reader = "test-reader-password-0123456789abcdef" }
  }
  expect_failures = [clevercloud_rust.bridge]
}

run "editor_on" {
  command = plan
  variables {
    editor = true
  }
  assert {
    condition     = jsonencode(output.program.accounts) == jsonencode({ editor = "full_admin", reader = "reader" })
    error_message = "editor = true gives GreyCat an editor account with the role project.sh declares for it, full_admin."
  }
  assert {
    condition     = output.program.admin_role == "viewer" && output.writer_password == null && !contains(keys(clevercloud_rust.bridge.environment), "SPARQL_WRITE_USER")
    error_message = "The editor account changes neither the admin role nor the bridge, which stays read-only."
  }
}

run "every_optional_account_on" {
  command = plan
  variables {
    editor          = true
    writer_username = "writer"
    automate        = {}
  }
  assert {
    condition     = jsonencode(output.program.accounts) == jsonencode({ automate = "automate", editor = "full_admin", reader = "reader", writer = "writer" })
    error_message = "Each account of project.sh reaches GreyCat with its declared role, or the role of its name."
  }
}

run "editor_without_its_password_refused" {
  command = plan
  variables {
    editor            = true
    account_passwords = { reader = "test-reader-password-0123456789abcdef" }
  }
  expect_failures = [clevercloud_rust.bridge]
}

run "program_settings_reach_the_program" {
  command = plan
  variables {
    program_settings = { TRIPLESTORE_GRAPHS_MAX = "1000", TRIPLESTORE_QUERY_TIMEOUT_SECONDS = "30" }
  }
  assert {
    condition     = jsonencode(output.program.program_settings) == jsonencode({ TRIPLESTORE_GRAPHS_MAX = "1000", TRIPLESTORE_QUERY_TIMEOUT_SECONDS = "30" })
    error_message = "program_settings reach the program declaration."
  }
}

run "unknown_program_setting_refused" {
  command = plan
  variables {
    program_settings = { TRIPLESTORE_UNKNOWN = "1" }
  }
  expect_failures = [var.program_settings]
}

run "program_setting_that_is_not_a_number_refused" {
  command = plan
  variables {
    program_settings = { TRIPLESTORE_GRAPHS_MAX = "many" }
  }
  expect_failures = [var.program_settings]
}

# Three ceilings exist in the bridge and in GreyCat under two names: set once, they reach both processes.
run "twin_ceilings_reach_both_processes" {
  command = plan
  variables {
    twin_ceilings = { iri_max_bytes = 4096, response_max_mib = 64, query_text_max_kib = 32 }
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["BRIDGE_IRI_MAX_BYTES"] == "4096" && clevercloud_rust.bridge.environment["BRIDGE_RESPONSE_MAX_MIB"] == "64" && clevercloud_rust.bridge.environment["BRIDGE_FEDERATION_QUERY_TEXT_MAX_KIB"] == "32"
    error_message = "The ceilings reach the bridge."
  }
  assert {
    condition     = jsonencode(output.program.program_settings) == jsonencode({ TRIPLESTORE_IRI_MAX_BYTES = "4096", TRIPLESTORE_QUERY_TEXT_MAX_KIB = "32", TRIPLESTORE_RESPONSE_MAX_MIB = "64" })
    error_message = "The same ceilings reach GreyCat, through the program declaration."
  }
}

run "twin_ceiling_on_the_bridge_side_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_IRI_MAX_BYTES = "4096" }
  }
  expect_failures = [var.bridge_settings]
}

run "twin_ceiling_on_the_greycat_side_refused" {
  command = plan
  variables {
    program_settings = { TRIPLESTORE_RESPONSE_MAX_MIB = "64" }
  }
  expect_failures = [var.program_settings]
}

run "iri_ceiling_out_of_its_range_refused" {
  command = plan
  variables {
    twin_ceilings = { iri_max_bytes = 100 }
  }
  expect_failures = [var.twin_ceilings]
}

run "settings_reach_the_bridge" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_UNION_DEFAULT_GRAPH = "1" }
  }
  assert {
    condition     = clevercloud_rust.bridge.environment["BRIDGE_LISTEN_ADDRESS"] == "0.0.0.0" && clevercloud_rust.bridge.environment["BRIDGE_UNION_DEFAULT_GRAPH"] == "1"
    error_message = "bridge_settings add settings beside those of the module."
  }
}

# bridge_settings refuses the names that the module sets: accepted, they would be lost under its values without a word.
run "bridge_listen_address_setting_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_LISTEN_ADDRESS = "127.0.0.1" }
  }
  expect_failures = [var.bridge_settings]
}

run "bridge_public_url_setting_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_PUBLIC_URL = "https://elsewhere.test/sparql" }
  }
  expect_failures = [var.bridge_settings]
}

run "bridge_trusted_proxies_setting_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_TRUSTED_PROXIES = "2" }
  }
  expect_failures = [var.bridge_settings]
}

run "bridge_test_setting_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_TEST_FEDERATION_HTTP = "1" }
  }
  expect_failures = [var.bridge_settings]
}

run "bridge_local_proxy_test_setting_refused" {
  command = plan
  variables {
    bridge_settings = { BRIDGE_TEST_LOCAL_TRUSTED_PROXIES = "1" }
  }
  expect_failures = [var.bridge_settings]
}

run "setting_outside_the_bridge_prefix_refused" {
  command = plan
  variables {
    bridge_settings = { LISTEN_ADDRESS = "0.0.0.0" }
  }
  expect_failures = [var.bridge_settings]
}

run "bad_rust_version_refused" {
  command = plan
  variables {
    bridge_rust_version = "stable"
  }
  expect_failures = [var.bridge_rust_version]
}

run "bridge_build_size_reaches_the_environment" {
  # The provider updates build_flavor without a deployment, and restarts an application whose environment changes:
  # a change of the build size thus deploys the bridge again.
  command = plan
  variables {
    bridge_flavor       = "S"
    bridge_build_flavor = "XL"
  }
  assert {
    condition     = clevercloud_rust.bridge.build_flavor == "XL" && clevercloud_rust.bridge.environment["SCENARIO_BUILD_FLAVOR"] == "XL"
    error_message = "The build size of the bridge reaches its environment."
  }
}

run "custom_domain" {
  command = plan
  variables {
    bridge_domain = "sparql.example.test"
  }
  assert {
    condition     = output.bridge_url == "https://sparql.example.test" && one(clevercloud_rust.bridge.vhosts).fqdn == "sparql.example.test"
    error_message = "A custom domain is the address of the bridge."
  }
}

run "same_reader_and_writer_refused" {
  command = plan
  variables {
    writer_username = "reader"
  }
  expect_failures = [var.writer_username]
}

run "writer_username_with_a_wrong_form_refused" {
  command = plan
  variables {
    writer_username = "Writer"
  }
  expect_failures = [var.writer_username]
}

run "network_group_missing_refused" {
  command = plan
  variables {
    network_group = ""
  }
  expect_failures = [var.network_group]
}

run "greycat_without_a_private_address_refused" {
  command = plan
  variables {
    greycat_private_url = ""
  }
  expect_failures = [var.greycat_private_url]
}

run "automation_application" {
  command = plan
  variables {
    automate = { tasks = ["convert_turtle", "load_triples"], cellar_id = "cellar_00000000-0000-0000-0000-000000000011", cellar_bucket = "sources" }
  }
  assert {
    condition     = jsonencode(output.program.accounts) == jsonencode({ automate = "automate", reader = "reader" })
    error_message = "GreyCat gets its automate account with the automation application."
  }
  assert {
    condition     = length(clevercloud_linux.automate[0].vhosts) == 0 && clevercloud_linux.automate[0].build_command == "./extensions/sparql/deploy/clevercloud/automate.sh build" && clevercloud_linux.automate[0].run_command == "./extensions/sparql/deploy/clevercloud/automate.sh run"
    error_message = "The automation application is a Linux application without public domain, built and started by automate.sh."
  }
  assert {
    condition     = clevercloud_linux.automate[0].deployment.repository == "file:///tmp/greycat-clever-cloud" && clevercloud_linux.automate[0].deployment.commit == "0123456789abcdef0123456789abcdef01234567"
    error_message = "The automation application builds from this repository at the commit deployed."
  }
  assert {
    condition     = clevercloud_linux.automate[0].environment["AUTOMATE_TASKS"] == "convert_turtle,load_triples" && clevercloud_linux.automate[0].environment["TARGET_URL"] == var.greycat_private_url && clevercloud_linux.automate[0].environment["TARGET_NAME"] == "triplestore"
    error_message = "The automation application runs its tasks against GreyCat inside the Network Group, under the name of the installation."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.automate[0].environment), "AUTOMATE_BENCHMARK_QUERIES")
    error_message = "Without a benchmark query file, the automation application receives none."
  }
  assert {
    condition     = clevercloud_linux.automate[0].environment["GC_AUTOMATE_PASSWORD"] == "test-automate-password-0123456789abcd"
    error_message = "The automation application receives the password that deploy/linux generated for automate."
  }
  assert {
    condition     = contains(clevercloud_linux.automate[0].dependencies, "cellar_00000000-0000-0000-0000-000000000011") && clevercloud_linux.automate[0].environment["CELLAR_BUCKET"] == "sources"
    error_message = "The Cellar of the sources is linked to the automation application."
  }
  assert {
    condition     = one([for g in clevercloud_linux.automate[0].networkgroups : g.networkgroup_id]) == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "The automation application joins the Network Group of GreyCat."
  }
}

run "automation_application_without_its_account_password_refused" {
  command = plan
  variables {
    automate          = {}
    account_passwords = { reader = "test-reader-password-0123456789abcdef" }
  }
  expect_failures = [clevercloud_rust.bridge]
}

run "benchmark_query_file_reaches_the_automation_application" {
  command = plan
  variables {
    automate = { tasks = ["benchmark"], benchmark_queries_file = "tests/benchmark_queries.json" }
  }
  assert {
    condition     = clevercloud_linux.automate[0].environment["AUTOMATE_BENCHMARK_QUERIES"] == filebase64("tests/benchmark_queries.json")
    error_message = "The benchmark query file of the caller reaches the automation application, in base64."
  }
  assert {
    condition     = !contains(keys(clevercloud_linux.automate[0].environment), "BENCHMARK_QUERIES_FILE")
    error_message = "automate.sh points BENCHMARK_QUERIES_FILE at the file it writes, on the disk of the application."
  }
}

run "benchmark_without_query_file_refused" {
  command = plan
  variables {
    automate = { tasks = ["load_triples", "benchmark"] }
  }
  expect_failures = [var.automate]
}

run "missing_benchmark_query_file_refused" {
  command = plan
  variables {
    automate = { tasks = ["benchmark"], benchmark_queries_file = "tests/missing.json" }
  }
  expect_failures = [var.automate]
}

run "benchmark_query_file_that_is_not_json_refused" {
  command = plan
  variables {
    automate = { tasks = ["benchmark"], benchmark_queries_file = "main.tf" }
  }
  expect_failures = [var.automate]
}

run "benchmark_query_file_setting_refused" {
  command = plan
  variables {
    automate = { tasks = ["benchmark"], benchmark_queries_file = "tests/benchmark_queries.json", settings = { BENCHMARK_QUERIES_FILE = "/tmp/other.json" } }
  }
  expect_failures = [var.automate]
}

run "target_setting_of_the_module_refused" {
  command = plan
  variables {
    automate = { settings = { TARGET_URL = "http://elsewhere.test:8080" } }
  }
  expect_failures = [var.automate]
}

run "setting_of_the_automation_script_refused" {
  command = plan
  variables {
    automate = { settings = { AUTOMATE_TEST_HEALTH_BIND = "0.0.0.0" } }
  }
  expect_failures = [var.automate]
}

run "bad_bridge_flavor_refused" {
  command = plan
  variables {
    bridge_flavor = "1XL"
  }
  expect_failures = [var.bridge_flavor]
}

run "bad_bridge_build_flavor_refused" {
  command = plan
  variables {
    bridge_build_flavor = "Large"
  }
  expect_failures = [var.bridge_build_flavor]
}

run "bad_automate_flavor_refused" {
  command = plan
  variables {
    automate = { flavor = "tiny" }
  }
  expect_failures = [var.automate]
}

run "bad_region_refused" {
  command = plan
  variables {
    region = "Paris"
  }
  expect_failures = [var.region]
}

run "bad_code_commit_refused" {
  command = plan
  variables {
    code = { repository = "file:///tmp/greycat-clever-cloud", commit = "main" }
  }
  expect_failures = [var.code]
}
