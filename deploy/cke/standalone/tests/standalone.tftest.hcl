# Tests of deploy/cke on its own, with simulated providers: nothing is created and no API is called. Every run is a
# plan. Values are fake test values, not secrets.

mock_provider "clevercloud" {
  mock_resource "clevercloud_kubernetes" {
    defaults = { id = "kubernetes_01TESTCLUSTER0000000000000000", kubeconfig = "apiVersion: v1\nkind: Config\n" }
  }
}

# One result for every external data source: the commit of the code, and the Network Group of the cluster.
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

mock_provider "random" {
  mock_resource "random_password" {
    defaults = { result = "testgeneratedvalue0123456789abcdefghijklmnopqrstu" }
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

run "one_command_deploys_examples_hello" {
  command = plan

  assert {
    condition     = output.program == { repository = "https://git.example.test/greycat-clever-cloud.git", commit = "0123456789abcdef0123456789abcdef01234567", folder = "examples/hello" }
    error_message = "With nothing but the organisation and the code, the cluster runs examples/hello of the commit deployed."
  }
  assert {
    condition     = output.cluster_id == "kubernetes_01TESTCLUSTER0000000000000000" && output.network_group == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "A cluster is created, and the installation uses the Network Group that CKE made for it."
  }
  assert {
    condition     = output.greycat_private_url == "http://kubernetes-apiserver_01TESTCLUSTER0000000000000000.m.ng_00000000-0000-0000-0000-000000000008.cc-ng.cloud:30880"
    error_message = "Members of the Network Group of the cluster reach GreyCat on the default NodePort, 30880."
  }
  assert {
    condition     = output.port_forward_command == "kubectl --kubeconfig kubeconfig -n greycat port-forward svc/greycat 18080:8080"
    error_message = "GreyCat is reached from this machine through kubectl port-forward."
  }
  assert {
    condition     = keys(output.account_passwords) == ["reader", "sensor"]
    error_message = "The accounts of examples/hello are created by default."
  }
}

run "own_program" {
  command = plan

  variables {
    program                = { repository = "https://git.example.test/my-program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "." }
    program_authentication = "test-account:test-token"
    accounts               = { writer = "writer" }
    admin_role             = "writer"
    launcher               = {}
    program_settings       = {}
  }

  assert {
    condition     = output.program == { repository = "https://git.example.test/my-program.git", commit = "89abcdef0123456789abcdef0123456789abcdef", folder = "." }
    error_message = "The program of its own repository is deployed at its commit."
  }
  assert {
    condition     = keys(output.account_passwords) == ["writer"]
    error_message = "The accounts of the program replace those of examples/hello."
  }
}

run "a_module_setting_reaches_the_module" {
  command = plan

  variables {
    namespace = "metrics"
  }

  assert {
    condition     = output.port_forward_command == "kubectl --kubeconfig kubeconfig -n metrics port-forward svc/greycat 18080:8080"
    error_message = "Every setting of the module is a variable of this configuration, passed as it is."
  }
}

run "short_passphrase_refused" {
  command = plan

  variables {
    state_passphrase = "short"
  }

  expect_failures = [var.state_passphrase]
}
