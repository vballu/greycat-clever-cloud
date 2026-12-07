# The Network Group of an installation, created with one description, then planned with another: the plan keeps the
# group as it is. The provider (clevercloud 3.1.0) refuses any update of a Network Group, and its plan of an update
# leaves the ID unknown, which also plans an update of the application that joins the group.
# Simulated provider: nothing is created and no API is called. Values below are fake test values.

mock_provider "clevercloud" {
  mock_resource "clevercloud_networkgroup" {
    defaults = { id = "ng_00000000-0000-0000-0000-000000000008", network = "10.101.0.0/16" }
  }
}

run "created" {
  command = apply
  module {
    source = "./modules/network-group"
  }
  variables {
    name        = "greycat-network"
    description = "An earlier description"
  }
  assert {
    condition     = output.id == "ng_00000000-0000-0000-0000-000000000008" && output.name == "greycat-network"
    error_message = "The Network Group is created under its name."
  }
}

run "description_changed_later" {
  command = plan
  module {
    source = "./modules/network-group"
  }
  variables {
    name        = "greycat-network"
    description = "Private network of GreyCat"
  }
  assert {
    condition     = output.description == "An earlier description"
    error_message = "A new description is not planned: the provider cannot update a Network Group."
  }
  assert {
    condition     = output.id == "ng_00000000-0000-0000-0000-000000000008"
    error_message = "The ID of the group stays known, so the application that joins it is not updated."
  }
}
