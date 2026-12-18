"""upgrade.tf, run by OpenTofu on the state of an installation made with a WireGuard gateway and with secrets in the
input of its steps: the blocks of upgrade.tf, in a module called with count as the example roots call it, with the
values of the module as variables, against the fake Clever Cloud API and the fake kubectl of conftest.py. OpenTofu runs
for real; terraform_data needs no provider.

Every token, password and kubeconfig here is a fake test value, not a secret.
"""

import json
import os
import shutil
import subprocess
import urllib.parse
from pathlib import Path

import pytest

from conftest import KUBECONFIG, NG, ORG, SECRET, TOKEN, gateway_peer, gateway_secret

ROOT = Path(__file__).resolve().parent.parent
OLD_KUBECONFIG = "apiVersion: v1\nkind: Config\n# test-old-kubeconfig-7890\n"  # fake test value
OLD_PASSWORD = "test-old-password-1357"  # fake test value
CURRENT_TOKEN = "test-current-token-2468"  # fake test value

# The resources of such a state, with what they kept in input: the gateway peer, the namespace and the objects, and the
# group of the gateway. The destroy steps of the namespace and of the group leave a mark, which must never appear.
OLD_STATE = '''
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

resource "terraform_data" "namespace" {
  triggers_replace = ["kubernetes_01TEST", "greycat"]
  input            = sensitive({ script = "%(script)s", kubeconfig = %(kubeconfig)s, namespace = "greycat" })

  provisioner "local-exec" {
    when    = destroy
    command = "touch \\"%(marks)s/namespace-deleted\\""
  }
}

resource "terraform_data" "objects" {
  triggers_replace = ["kubernetes_01TEST", "digest-1"]
  input            = sensitive("kind: Secret\\ndata: {GC_ADMIN_PASSWORD: %(password)s}\\n")
}

module "network_group" {
  source = "./network-group"
  count  = 1
}
'''

GROUP = '''
resource "terraform_data" "group" {
  input = "%(marks)s"

  provisioner "local-exec" {
    when    = destroy
    command = "touch \\"${self.input}/group-destroyed\\""
  }
}
'''

# What upgrade.tf reads of the rest of the module, with the current credentials and kubeconfig, and objects as
# kubernetes.tf writes it: no input.
MODULE = '''
variable "clever_token" {
  sensitive = true
  default   = "%(token)s"
}

variable "clever_secret" {
  sensitive = true
  default   = "%(secret)s"
}

variable "organisation" {
  default = "%(organisation)s"
}

variable "name" {
  default = "test"
}

variable "namespace" {
  default = "greycat"
}

locals {
  cke        = "%(script)s"
  kubeconfig = sensitive(%(kubeconfig)s)
}

resource "terraform_data" "objects" {
  triggers_replace = ["kubernetes_01TEST", "digest-1"]
}
'''


def tofu(folder, *arguments):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_CLI_ARGS", "TF_CLI_CONFIG_FILE",
                                                                     "TOFU_CLI_CONFIG_FILE"))}
    asks = ["-input=false"] if arguments[0] != "state" else []
    done = subprocess.run(["tofu", *arguments, "-no-color", *asks], cwd=folder, capture_output=True, text=True,
                          timeout=20, env=env)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    return done.stdout + done.stderr


def installation(tmp_path):
    """A root that calls the module folder cke with count, its state holding the gateway, the namespace, the objects
    and the group, then the module folder as it is now: upgrade.tf and the rest of the module."""
    root, module, marks = tmp_path / "root", tmp_path / "root" / "cke", tmp_path / "marks"
    (module / "network-group").mkdir(parents=True)
    marks.mkdir()
    (root / "main.tf").write_text('module "cke" {\n  source = "./cke"\n  count  = 1\n}\n')
    old = {"script": ROOT / "scripts" / "cke.py", "token": TOKEN, "secret": SECRET, "organisation": ORG, "group": NG,
           "kubeconfig": json.dumps(OLD_KUBECONFIG), "marks": marks, "password": OLD_PASSWORD}
    (module / "main.tf").write_text(OLD_STATE % old)
    (module / "network-group" / "main.tf").write_text(GROUP % old)
    tofu(root, "init")
    tofu(root, "apply", "-auto-approve")
    shutil.rmtree(module)
    module.mkdir()
    shutil.copy(ROOT / "upgrade.tf", module / "upgrade.tf")
    (module / "module.tf").write_text(MODULE % {**old, "token": CURRENT_TOKEN, "kubeconfig": json.dumps(KUBECONFIG)})
    tofu(root, "init")
    return root, marks


def gateway(api, kube):
    """The gateway of this installation: its Secret in the namespace, its peer and parent member in its group."""
    gateway_secret(kube)
    gateway_peer(api.peers)
    api.members.append({"id": "external_test-parent-1", "kind": "EXTERNAL"})


def removed_with_the_current_credentials(api, kube):
    deletes = [r for r in api.requests if r["method"] == "DELETE"]
    assert [r["path"].split(NG, 1)[1] for r in deletes] == ["/external-peers/peer-of-the-gateway-1",
                                                            "/members/external_test-parent-1"]
    assert all(f'oauth_token="{urllib.parse.quote(CURRENT_TOKEN)}"' in r["auth"] for r in api.requests)
    assert [(c["argv"][2:], c["config"]) for c in kube.calls()] == [
        (["-n", "greycat", "get", "secret", "gateway-wireguard", "--ignore-not-found", "-o", "json"], KUBECONFIG),
        (["-n", "greycat", "delete", "deployment/gateway-wireguard", "secret/gateway-wireguard", "--ignore-not-found"],
         KUBECONFIG)]


# Up to six OpenTofu commands, each bounded at 20 s (tofu above), well under a second each on a workstation: the bound
# of the test leaves room for a busy runner.
@pytest.mark.timeout(150)
def test_a_plan_of_the_upgrade_shows_what_the_state_kept_in_clear(tmp_path, kube, api):
    """Why the README asks to drop these resources from the state first: forgetting the gateway peer and the
    namespace, and changing the objects, shows their input, copied to output, in clear."""
    root, _ = installation(tmp_path)
    out = tofu(root, "plan")
    for secret in (TOKEN, SECRET, "test-old-kubeconfig-7890", OLD_PASSWORD):
        assert secret in out, secret


@pytest.mark.timeout(150)  # same bound and reason as above
def test_the_upgrade_after_the_state_rm_of_the_readme_shows_no_secret_and_removes_the_gateway(tmp_path, kube, api):
    gateway(api, kube)
    root, marks = installation(tmp_path)
    out = tofu(root, "state", "rm", *(f"module.cke[0].terraform_data.{name}" for name in ("gateway_peer", "namespace",
                                                                                       "objects")))
    out += tofu(root, "apply", "-auto-approve")
    for secret in (TOKEN, SECRET, "test-old-kubeconfig-7890", OLD_PASSWORD, CURRENT_TOKEN, "test-kubeconfig-4567"):
        assert secret not in out, secret
    removed_with_the_current_credentials(api, kube)
    assert list(marks.iterdir()) == []
    assert tofu(root, "state", "list").split() == ["module.cke[0].terraform_data.gateway_removal",
                                                   "module.cke[0].terraform_data.objects"]


@pytest.mark.timeout(150)  # same bound and reason as above
def test_the_upgrade_runs_no_destroy_step_of_the_state(tmp_path, kube, api):
    """Without the state rm: the namespace is not deleted, the group is not destroyed, and the gateway goes all the
    same, with the current credentials."""
    gateway(api, kube)
    root, marks = installation(tmp_path)
    tofu(root, "apply", "-auto-approve")
    removed_with_the_current_credentials(api, kube)
    assert list(marks.iterdir()) == []
    assert tofu(root, "state", "list").split() == ["module.cke[0].terraform_data.gateway_removal",
                                                   "module.cke[0].terraform_data.objects"]


@pytest.mark.timeout(150)  # same bound and reason as above
def test_a_destroy_before_any_apply_of_this_version_leaves_the_namespace(tmp_path, kube, api):
    """Why the README asks for an apply before destroy: the namespace step of the state goes without its deletion,
    which this configuration no longer holds, and destroy reports success."""
    root, marks = installation(tmp_path)
    assert "Destroy complete!" in tofu(root, "destroy", "-auto-approve")
    assert list(marks.iterdir()) == []
