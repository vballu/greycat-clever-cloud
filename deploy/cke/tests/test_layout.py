"""Static checks of the module and of its root configuration standalone/, for what a plan with simulated providers
cannot show."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = ROOT.parent.parent
STANDALONE = ROOT / "standalone"
# The variables whose default, in standalone/, is the program of examples/hello and its declarations.
DEFAULT_PROGRAM = ("program", "accounts", "admin_role", "launcher", "program_settings")


def names(kind, text):
    return re.findall(rf'^{kind} "([a-z_]+)"', text, re.MULTILINE)


def block(text, kind, name):
    return re.search(rf'^{kind} "{name}" {{\n(.*?)^}}', text, re.MULTILINE | re.DOTALL).group(1)


def without_defaults(text, variables):
    """The text with the default line of each of these variables removed."""
    for name in variables:
        body = block(text, "variable", name)
        text = text.replace(body, re.sub(r"^  default\s+= .*\n", "", body, flags=re.MULTILINE))
    return text


def test_the_module_configures_no_provider():
    # A module with its own provider block cannot be called with count: the roots configure the providers.
    for path in ROOT.glob("*.tf"):
        assert not re.search(r'^provider "', path.read_text(), re.MULTILINE), path.name


def test_the_standalone_variables_start_with_the_module_variables():
    # A copy, unchanged but for the defaults of the program: a check added to the module reaches the root too.
    module = (ROOT / "variables.tf").read_text()
    standalone = (STANDALONE / "variables.tf").read_text()
    assert without_defaults(standalone, DEFAULT_PROGRAM).startswith(
        without_defaults(module, DEFAULT_PROGRAM).rstrip("\n") + "\n")
    assert names("variable", standalone) == [*names("variable", module), "state_passphrase"]


def test_the_default_program_of_standalone_is_examples_hello_with_its_declarations():
    hello = (REPOSITORY / "examples" / "hello" / "main.tf").read_text()
    declared = dict(re.findall(r"^  ([a-z_]+)\s+= (\{.*\}|\"[a-z]+\")$", hello[:hello.index("\n}\n")], re.MULTILINE))
    standalone = (STANDALONE / "variables.tf").read_text()
    defaults = {name: re.search(r"^  default\s+= (.*)$", block(standalone, "variable", name), re.MULTILINE).group(1)
                for name in DEFAULT_PROGRAM}
    assert defaults == declared


def test_the_standalone_root_passes_every_module_variable():
    variables = names("variable", (ROOT / "variables.tf").read_text())
    text = (STANDALONE / "main.tf").read_text()
    start = text.index('module "greycat" {')
    passed = dict(re.findall(r"^\s+([a-z_]+)\s+=\s+(\S+)$", text[start:text.index("\n}\n", start) + 3], re.MULTILINE))
    assert re.search(r'^  source = "\./\.\."$', text, re.MULTILINE)
    assert {name: passed.get(name) for name in variables} == {name: f"var.{name}" for name in variables}


def test_the_standalone_root_returns_every_module_output_with_the_same_sensitivity():
    module = (ROOT / "outputs.tf").read_text()
    standalone = (STANDALONE / "outputs.tf").read_text()
    assert names("output", module) == names("output", standalone)
    for name in names("output", module):
        assert ("sensitive = true" in block(standalone, "output", name)) == \
            ("sensitive   = true" in block(module, "output", name)), name


def test_the_standalone_state_is_encrypted_and_enforced():
    versions = (STANDALONE / "versions.tf").read_text()
    assert versions.count("enforced = true") == 2
    assert "passphrase = var.state_passphrase" in versions
    assert re.search(r'^provider "clevercloud" \{', versions, re.MULTILINE)


def test_the_lock_files_of_the_providers_are_tracked_and_match_their_constraints():
    # tofu init writes .terraform.lock.hcl, neither tracked nor ignored: it is tracked, with every checksum.
    for folder in (ROOT, STANDALONE):
        lock = folder / ".terraform.lock.hcl"
        tracked = subprocess.run(["git", "-C", str(REPOSITORY), "ls-files", "--error-unmatch", str(lock)],
                                 capture_output=True, timeout=10)
        assert tracked.returncode == 0, lock
        wanted = dict(re.findall(r'source\s+= "([^"]+)"\n\s+version = "([^"]+)"', (folder / "versions.tf").read_text()))
        locked = dict(re.findall(r'provider "registry\.opentofu\.org/([^"]+)" \{\n\s+version\s+= "[^"]+"\n'
                                 r'\s+constraints = "([^"]+)"', lock.read_text()))
        assert {k.lower(): v for k, v in wanted.items()} == locked, folder.name
