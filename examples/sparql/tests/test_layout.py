"""Static checks of the root configurations of the examples, for what a plan with simulated providers cannot show: the
lock file of the providers, the settings that reach the modules, and the example of settings."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = ROOT.parent.parent
# The examples whose root configuration this folder checks: this one, examples/hello and examples/metrics.
EXAMPLES = (ROOT, REPOSITORY / "examples" / "hello", REPOSITORY / "examples" / "metrics")


def variables(folder):
    return re.findall(r'^variable "([a-z_]+)"', (folder / "variables.tf").read_text(), re.MULTILINE)


def test_the_lock_file_of_the_providers_is_tracked_and_matches_their_constraints():
    # tofu init writes .terraform.lock.hcl, neither tracked nor ignored: it is tracked, with every checksum.
    for folder in EXAMPLES:
        lock = folder / ".terraform.lock.hcl"
        tracked = subprocess.run(["git", "-C", str(REPOSITORY), "ls-files", "--error-unmatch", str(lock)],
                                 capture_output=True, timeout=10)
        assert tracked.returncode == 0, lock
        wanted = dict(re.findall(r'source\s+= "([^"]+)"\n\s+version = "([^"]+)"', (folder / "versions.tf").read_text()))
        locked = dict(re.findall(r'provider "registry\.opentofu\.org/([^"]+)" \{\n\s+version\s+= "[^"]+"\n'
                                 r'\s+constraints = "([^"]+)"', lock.read_text()))
        assert wanted and {k.lower(): v for k, v in wanted.items()} == locked, folder.name


def test_the_module_gets_the_default_graph_of_the_bridge():
    # example.tftest.hcl checks the value of local.bridge_settings, the bridge_settings variable with the union default
    # graph; this checks that the module receives it, and that no benchmark query names a graph, which the union
    # default graph would not need.
    main = (ROOT / "main.tf").read_text()
    assert re.search(r"^  bridge_settings\s+= local\.bridge_settings$", main, re.MULTILINE)
    for tutorial in ("eurovoc", "dbpedia"):
        assert "GRAPH <" not in (ROOT / tutorial / "benchmark_queries.json").read_text(), tutorial


def test_every_setting_of_the_modules_offered_here_reaches_them():
    # A variable that no module reads is no error, so a setting that does not reach its module fails nowhere else.
    # tofu test cannot see the build sizes, which no output gives.
    main = (ROOT / "main.tf").read_text()
    for name in ("network_group", "greycat_build_flavor", "backup", "backup_repository_key_id",
                 "backup_repository_key_secret", "backup_repository_password", "restic_release", "bridge_build_flavor"):
        assert len(re.findall(rf"^  {name}\s+= var\.{name}$", main, re.MULTILINE)) == 1, name
    hello = (REPOSITORY / "examples" / "hello" / "main.tf").read_text()
    for name in ("backup", "backup_repository_key_id", "backup_repository_key_secret", "backup_repository_password",
                 "restic_release"):
        assert len(re.findall(rf"^  {name}\s+= var\.{name}$", hello, re.MULTILINE)) == 1, name


def test_every_variable_reaches_the_configuration():
    # A variable that nothing reads is no error to OpenTofu: a setting given would be dropped without a word. target of
    # this example is read by its own check alone: the command is the same as for the other examples, linux only.
    for folder in EXAMPLES:
        text = "".join(path.read_text() for path in sorted(folder.glob("*.tf")) if path.name != "variables.tf")
        unread = [name for name in variables(folder) if f"var.{name}" not in text]
        assert unread == (["target"] if folder == ROOT else []), folder.name


def test_the_example_of_settings_carries_values_the_configuration_accepts():
    # What the example of settings shows, set or commented out, is a variable of the configuration, in the form its
    # checks accept, and nothing is left "to fill in" that the repository knows.
    for folder in EXAMPLES:
        example = (folder / "terraform.tfvars.example").read_text()
        assert "to fill in" not in example.lower(), folder.name
        named = re.findall(r"^(?:# )?([a-z_]+)\s+= ", example, re.MULTILINE)
        assert named and set(named) <= set(variables(folder)), (folder.name, set(named) - set(variables(folder)))
        assert re.search(r'^organisation = "orga_[0-9a-f-]+"$', example, re.MULTILINE), folder.name
        assert re.search(r'^  repository = "https://[^"\s]+"$', example, re.MULTILINE), folder.name
        assert re.search(r'^  commit     = "<commit you have read, 40 hexadecimal characters>"$', example, re.MULTILINE)
    sparql = (ROOT / "terraform.tfvars.example").read_text()
    queries = re.search(r'queries_file = "([^"]+)"', sparql).group(1)
    assert (ROOT / queries).is_file(), queries
