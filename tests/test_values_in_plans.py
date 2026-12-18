"""The steps of the modules that keep a secret for their destroy step show it in no plan and no apply.

OpenTofu copies the input of a terraform_data to its output, which it never marks sensitive: a plan that replaces,
removes or changes the resource shows that output in clear (test_opentofu_shows_the_output_of_terraform_data_in_clear).
So the steps keep their secret in triggers_replace, which OpenTofu keeps marked sensitive, and nothing secret in input.
Each case takes the resource block as the module writes it, in a configuration of its own whose variables stand for
the values of the module, runs it with OpenTofu, a fake script in place of the one of the module, and fake secrets,
then reads every word OpenTofu printed. terraform_data needs no provider.

Every secret here is a fake test value.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parent.parent

# Records each call of the fake script, its arguments and its environment, to calls.jsonl beside it.
FAKE_SCRIPT = '''import json, os, sys
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ)}) + "\\n")
'''


def block(path, header):
    """The block that opens with header, as the file writes it, up to its closing brace."""
    text = (REPOSITORY / path).read_text()
    start = text.index(header + " {\n")
    return text[start:text.index("\n}\n", start) + 3]


def configuration(folder, text, values, secrets):
    """A configuration of the block text: each local. and var. a variable, sensitive when it holds a secret, set from
    values; depends_on and preconditions left out, as they name what the configuration does not hold."""
    text = re.sub(r"\blocal\.", "var.", text)
    text = re.sub(r"\n  depends_on = \[[^\]]*\]\n", "\n", text)
    text = re.sub(r"\n    precondition \{\n.*?\n    \}", "", text, flags=re.DOTALL)
    names = sorted(set(re.findall(r"\bvar\.([a-z_]+)", text)))
    assert set(names) <= set(values), set(names) - set(values)
    variables = "".join(f'variable "{n}" {{\n  sensitive = {"true" if n in secrets else "false"}\n}}\n' for n in names)
    (folder / "main.tf").write_text(variables + text)
    set_values(folder, values)


def set_values(folder, values):
    (folder / "terraform.tfvars.json").write_text(json.dumps(values))


def tofu(folder, *arguments):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_CLI_ARGS", "TF_CLI_CONFIG_FILE",
                                                                     "TOFU_CLI_CONFIG_FILE", "TF_VAR_"))}
    asks = ["-input=false"] if arguments[0] != "state" else []
    done = subprocess.run(["tofu", *arguments, "-no-color", *asks], cwd=folder, capture_output=True, text=True,
                          timeout=20, env=env)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    return done.stdout + done.stderr


def calls(folder):
    log = folder / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def shows_none(out, *secrets):
    for secret in secrets:
        assert secret not in out, f"{secret} shown:\n{out}"


def fake_script(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FAKE_SCRIPT)
    return path


# Five to seven OpenTofu commands, each bounded at 20 s (tofu above), well under a second each on a workstation: the
# bound of the test leaves room for a busy runner.
@pytest.mark.timeout(150)
def test_opentofu_shows_the_output_of_terraform_data_in_clear(tmp_path):
    """Why no step keeps a secret in input: a sensitive input, copied to output, is shown there in clear by the plan
    that replaces the step, and by the plan that removes it."""
    configuration(tmp_path, 'resource "terraform_data" "step" {\n  input = { secret = var.secret }\n}\n',
                  {"secret": "fake-pinned-secret-1"}, {"secret"})
    tofu(tmp_path, "init")
    shows_none(tofu(tmp_path, "apply", "-auto-approve"), "fake-pinned-secret-1")
    set_values(tmp_path, {"secret": "fake-pinned-secret-2"})
    assert "fake-pinned-secret-1" in tofu(tmp_path, "plan")
    assert "fake-pinned-secret-1" in tofu(tmp_path, "plan", "-destroy")


def run_kept_secret(folder, values, secret, rotated, rekeyed):
    """create, a new secret alone, a replacement, destroy: no command shows a secret; the destroy step of each
    instance gets the secret it was created with."""
    all_secrets = (values[secret], rotated[secret], rekeyed[secret])
    tofu(folder, "init")
    shows_none(tofu(folder, "apply", "-auto-approve"), *all_secrets)
    set_values(folder, rotated)
    out = tofu(folder, "plan")
    shows_none(out, *all_secrets)
    assert "No changes." in out
    set_values(folder, rekeyed)
    shows_none(tofu(folder, "apply", "-auto-approve"), *all_secrets)
    shows_none(tofu(folder, "destroy", "-auto-approve"), *all_secrets)


KUBECONFIG = "apiVersion: v1\nkind: Config\n# fake-kubeconfig-secret-{}\n"


@pytest.mark.timeout(150)  # same bound and reason as above
def test_the_namespace_step_of_deploy_cke_keeps_its_kubeconfig_out_of_every_output(tmp_path):
    script = fake_script(tmp_path / "scripts" / "cke.py")
    values = {"cke": str(script), "cluster_id": "kubernetes_01TEST", "namespace": "greycat",
              "kubeconfig": KUBECONFIG.format(1), "force_destroy_data": True}
    configuration(tmp_path, block("deploy/cke/kubernetes.tf", 'resource "terraform_data" "namespace_deletion"'),
                  values, {"kubeconfig"})
    run_kept_secret(tmp_path, values, "kubeconfig", {**values, "kubeconfig": KUBECONFIG.format(2)},
                    {**values, "namespace": "metrics", "kubeconfig": KUBECONFIG.format(3)})
    deletions = [(c["argv"], c["env"]["NAMESPACE"], c["env"]["KUBECONFIG_CONTENT"], c["env"]["FORCE_DESTROY"])
                 for c in calls(script.parent)]
    # the namespace replaced, with the kubeconfig kept when it was made; then the new one, with its own
    assert deletions == [(["delete-namespace"], "greycat", KUBECONFIG.format(1), "true"),
                         (["delete-namespace"], "metrics", KUBECONFIG.format(3), "true")]


@pytest.mark.timeout(150)  # same bound and reason as above
def test_the_manifest_of_deploy_cke_reaches_kubectl_and_no_output(tmp_path):
    script = fake_script(tmp_path / "scripts" / "cke.py")
    manifest = "kind: Secret\ndata: {{GC_ADMIN_PASSWORD: fake-password-secret-{}}}\n"
    values = {"cke": str(script), "cluster_id": "kubernetes_01TEST", "namespace": "greycat",
              "kubeconfig": KUBECONFIG.format(1), "manifest": manifest.format(1), "volume_size": "20Gi",
              "maintenance": False, "greycat_start_seconds": 3600}
    configuration(tmp_path, block("deploy/cke/kubernetes.tf", 'resource "terraform_data" "objects"'), values,
                  {"kubeconfig", "manifest"})
    tofu(tmp_path, "init")
    shows_none(tofu(tmp_path, "apply", "-auto-approve"), "fake-password-secret", "fake-kubeconfig-secret")
    set_values(tmp_path, {**values, "manifest": manifest.format(2)})
    out = tofu(tmp_path, "apply", "-auto-approve")
    shows_none(out, "fake-password-secret", "fake-kubeconfig-secret")
    assert "must be replaced" in out
    shows_none(tofu(tmp_path, "destroy", "-auto-approve"), "fake-password-secret", "fake-kubeconfig-secret")
    applied = [(c["argv"], c["env"]["MANIFEST"]) for c in calls(script.parent)]
    assert applied == [(["apply"], manifest.format(1)), (["apply"], manifest.format(2))]


@pytest.mark.timeout(150)  # same bound and reason as above
def test_the_backup_bucket_emptying_of_deploy_linux_keeps_its_key_out_of_every_output(tmp_path):
    script = fake_script(tmp_path / "scripts" / "stack.py")
    text = block("deploy/linux/backup.tf", 'resource "terraform_data" "backup_bucket_emptying"')
    text = (text.replace("clevercloud_cellar.backup[0].", "var.cellar_")
                .replace("clevercloud_cellar_bucket.backup[0].id", "var.bucket"))
    values = {"backup_cellar": True, "cellar_id": "cellar_1", "cellar_host": "cellar.example.org",
              "cellar_key_id": "TESTKEYID", "cellar_key_secret": "fake-cellar-secret-1", "bucket": "backup-1",
              "force_destroy_data": True}
    configuration(tmp_path, text, values, {"cellar_key_secret"})
    run_kept_secret(tmp_path, values, "cellar_key_secret", {**values, "cellar_key_secret": "fake-cellar-secret-2"},
                    {**values, "bucket": "backup-2", "cellar_key_secret": "fake-cellar-secret-3"})
    emptied = [(c["argv"], c["env"]["BUCKET"], c["env"]["CELLAR_KEY_SECRET"]) for c in calls(script.parent)]
    assert emptied == [(["empty-bucket"], "backup-1", "fake-cellar-secret-1"),
                       (["empty-bucket"], "backup-2", "fake-cellar-secret-3")]


@pytest.mark.timeout(150)  # same bound and reason as above
def test_the_bucket_emptying_of_compare_oxigraph_keeps_its_key_out_of_every_output(tmp_path):
    script = fake_script(tmp_path / "stack.py")
    keys = {"host": "cellar.example.org", "key_id": "TESTKEYID", "key_secret": "fake-cellar-secret-1"}
    values = {"cellar_keys": keys, "cellar": {"bucket": "oxigraph-1"}, "force_destroy_data": True, "stack": str(script)}
    configuration(tmp_path, block("examples/sparql/compare-oxigraph/main.tf",
                                  'resource "terraform_data" "cellar_bucket_emptying"'), values, {"cellar_keys"})
    tofu(tmp_path, "init")
    shows_none(tofu(tmp_path, "apply", "-auto-approve"), "fake-cellar-secret")
    set_values(tmp_path, {**values, "cellar_keys": {**values["cellar_keys"], "key_secret": "fake-cellar-secret-2"}})
    out = tofu(tmp_path, "plan")
    shows_none(out, "fake-cellar-secret")
    assert "No changes." in out
    shows_none(tofu(tmp_path, "destroy", "-auto-approve"), "fake-cellar-secret")
    # the key kept when the step was made: a new key is taken by dropping the step from the state, never by replacing it
    assert [(c["argv"], c["env"]["CELLAR_KEY_SECRET"]) for c in calls(script.parent)] == [
        (["empty-bucket"], "fake-cellar-secret-1")]


@pytest.mark.parametrize("case", ["namespace", "backup"])
@pytest.mark.timeout(150)  # same bound and reason as above
def test_a_new_secret_is_kept_after_a_state_rm_and_an_apply_without_any_step(tmp_path, case):
    """The way the READMEs give to renew a kept secret (a revoked kubeconfig, a new Cellar key): no step runs, and
    the next destroy uses the new secret."""
    if case == "namespace":
        script = fake_script(tmp_path / "scripts" / "cke.py")
        values = {"cke": str(script), "cluster_id": "kubernetes_01TEST", "namespace": "greycat",
                  "kubeconfig": KUBECONFIG.format(1), "force_destroy_data": True}
        configuration(tmp_path, block("deploy/cke/kubernetes.tf", 'resource "terraform_data" "namespace_deletion"'),
                      values, {"kubeconfig"})
        secret, renewed, address, given = "kubeconfig", KUBECONFIG.format(2), "terraform_data.namespace_deletion", \
            "KUBECONFIG_CONTENT"
    else:
        script = fake_script(tmp_path / "scripts" / "stack.py")
        text = block("deploy/linux/backup.tf", 'resource "terraform_data" "backup_bucket_emptying"')
        text = (text.replace("clevercloud_cellar.backup[0].", "var.cellar_")
                    .replace("clevercloud_cellar_bucket.backup[0].id", "var.bucket"))
        values = {"backup_cellar": True, "cellar_id": "cellar_1", "cellar_host": "cellar.example.org",
                  "cellar_key_id": "TESTKEYID", "cellar_key_secret": "fake-cellar-secret-1", "bucket": "backup-1",
                  "force_destroy_data": True}
        configuration(tmp_path, text, values, {"cellar_key_secret"})
        secret, renewed, address, given = "cellar_key_secret", "fake-cellar-secret-2", \
            "terraform_data.backup_bucket_emptying[0]", "CELLAR_KEY_SECRET"
    tofu(tmp_path, "init")
    tofu(tmp_path, "apply", "-auto-approve")
    set_values(tmp_path, {**values, secret: renewed})
    tofu(tmp_path, "state", "rm", address)
    out = tofu(tmp_path, "apply", "-auto-approve")
    shows_none(out, values[secret], renewed)
    assert calls(script.parent) == []
    tofu(tmp_path, "destroy", "-auto-approve")
    assert [c["env"][given] for c in calls(script.parent)] == [renewed]
