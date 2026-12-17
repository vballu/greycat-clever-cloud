"""upgrade.tf, run by OpenTofu on the state of an installation that reached GreyCat through a WireGuard gateway: the
removed blocks of the module, alone in a module called with count as the example roots call it, against the fake
Clever Cloud API and the fake kubectl of conftest.py. OpenTofu runs for real; terraform_data needs no provider.

Every token and kubeconfig here is a fake test value, not a secret.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import KUBECONFIG, NG, ORG, SECRET, TOKEN

ROOT = Path(__file__).resolve().parent.parent

# The resources that held the gateway and its group, as the state of such an installation has them.
GATEWAY_STATE = '''
resource "terraform_data" "gateway_peer" {
  count = 1
  input = sensitive({
    SCRIPT             = "%(script)s"
    CLEVER_TOKEN       = "%(token)s"
    CLEVER_SECRET      = "%(secret)s"
    ORGANISATION       = "%(organisation)s"
    NETWORK_GROUP      = "%(group)s"
    PEER_NAME          = "test-gateway"
    NAMESPACE          = "greycat"
    KUBECONFIG_CONTENT = %(kubeconfig)s
  })
}

module "network_group" {
  source = "./network-group"
  count  = 1
}
'''

# The group of the gateway: its destroy step leaves a mark, which must never appear.
GROUP = '''
resource "terraform_data" "group" {
  input = "%(mark)s"

  provisioner "local-exec" {
    when    = destroy
    command = "touch \\"${self.input}\\""
  }
}
'''


def tofu(folder, *arguments, check=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_CLI_ARGS", "TF_CLI_CONFIG_FILE",
                                                                     "TOFU_CLI_CONFIG_FILE"))}
    done = subprocess.run(["tofu", *arguments, "-no-color"], cwd=folder, capture_output=True, text=True,
                          timeout=20, env=env)
    assert not check or done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    return done


def installation(tmp_path):
    """A root that calls the module folder cke with count, its state holding the gateway and its group."""
    root = tmp_path / "root"
    module = root / "cke"
    (module / "network-group").mkdir(parents=True)
    (root / "main.tf").write_text('module "cke" {\n  source = "./cke"\n  count  = 1\n}\n')
    values = {"script": ROOT / "scripts" / "cke.py", "token": TOKEN, "secret": SECRET, "organisation": ORG, "group": NG,
              "kubeconfig": json.dumps(KUBECONFIG)}
    (module / "main.tf").write_text(GATEWAY_STATE % values)
    (module / "network-group" / "main.tf").write_text(GROUP % {"mark": tmp_path / "group-destroyed"})
    tofu(root, "init", "-input=false")
    tofu(root, "apply", "-auto-approve", "-input=false")
    return root, module


def upgrade(root, module, check=True):
    """The module folder holds upgrade.tf alone: its configuration has no resource of the gateway."""
    shutil.rmtree(module)
    module.mkdir()
    shutil.copy(ROOT / "upgrade.tf", module / "upgrade.tf")
    tofu(root, "init", "-input=false")
    return tofu(root, "apply", "-auto-approve", "-input=false", check=check)


# Five tofu commands, each bounded at 20 s (tofu below): two init, two apply and a state list, about 2 s each on a
# workstation; the bound of the test leaves room for a busy runner.
@pytest.mark.timeout(120)
def test_the_upgrade_removes_the_gateway_peer_its_member_and_its_objects_and_keeps_the_group(tmp_path, kube, api):
    api.members.append({"id": "external_test-parent", "kind": "EXTERNAL"})
    api.peers.append({"id": "peer-of-the-gateway", "type": "ExternalPeer", "label": "test-gateway",
                      "parentMember": "external_test-parent"})
    nodes = ([m for m in api.members if m["kind"] != "EXTERNAL"], [p for p in api.peers if p["type"] != "ExternalPeer"])
    root, module = installation(tmp_path)

    out = upgrade(root, module).stdout

    assert "1 destroyed, 1 forgotten" in out
    assert (api.members, api.peers) == nodes
    assert [r["path"].split(NG, 1)[1] for r in api.requests if r["method"] == "DELETE"] == [
        "/external-peers/peer-of-the-gateway", "/members/external_test-parent"]
    assert [c["argv"][2:] for c in kube.calls()] == [["-n", "greycat", "delete", "deployment/gateway-wireguard",
                                                      "secret/gateway-wireguard", "--ignore-not-found"]]
    assert kube.calls()[0]["config"] == KUBECONFIG
    # the group is left to the operator, with the applications still linked to it
    assert not (tmp_path / "group-destroyed").exists()
    assert tofu(root, "state", "list").stdout == ""


# Five tofu commands, each bounded at 20 s (tofu below): two init, two apply and a state list, about 2 s each on a
# workstation; the bound of the test leaves room for a busy runner.
@pytest.mark.timeout(120)
def test_a_removal_that_fails_stops_the_apply_and_keeps_the_peer_in_the_state(tmp_path, kube, api):
    root, module = installation(tmp_path)
    api.redirect = True
    done = upgrade(root, module, check=False)
    assert done.returncode == 1 and "HTTP 302" in done.stderr
    assert TOKEN not in done.stderr and SECRET not in done.stderr
    assert kube.calls() == []
    assert "module.cke[0].terraform_data.gateway_peer[0]" in tofu(root, "state", "list").stdout
