"""The settings that each root configuration sends to GreyCat by default pass the launcher's own checks.

A default that the launcher refuses stops GreyCat at start (METRICS_BACKUP_HOURS=0, for instance, under a range
0:8760 that the program declares), and nothing before the start sees it: OpenTofu checks
the form of the declarations, never the values against them. Here, for each example and each standalone root, OpenTofu
itself computes what the configuration hands to its GreyCat module with every variable left at its default (tofu
console, with no provider called), then the module computes the environment of GreyCat from it, and the launcher of
deploy/launcher reads that environment, with the adapter that the deployments put at scripts/project.sh, up to the end
of its checks of the settings.

The launcher has no mode that checks without starting: its storage folder is given as a file, which it refuses right
after its checks of the settings, accounts and passwords, before it touches anything. That refusal, and no other, means
that every setting passed.

Needs tofu, and the providers of the roots and of the modules, which `tofu init` installs (as the tofu steps do).
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parent.parent
LAUNCHER = REPOSITORY / "deploy" / "launcher"
MODULES = {"linux": REPOSITORY / "deploy" / "linux", "cke": REPOSITORY / "deploy" / "cke"}

# The roots, each with the module blocks that run GreyCat and the module each block calls, and the target that selects
# it (None: a root without target).
ROOTS = [
    ("examples/hello", "linux", "linux", "linux"),
    ("examples/hello", "cke", "cke", "cke"),
    ("examples/metrics", "linux", "linux", "linux"),
    ("examples/metrics", "cke", "cke", "cke"),
    ("examples/sparql", "linux", "linux", "linux"),
    ("deploy/linux/standalone", "greycat", "linux", None),
    ("deploy/cke/standalone", "greycat", "cke", None),
]

# The inputs of a GreyCat module that make its environment: the others name resources, sizes or secrets.
ENVIRONMENT_INPUTS = ("program", "accounts", "admin_role", "start_check", "launcher", "program_settings",
                      "greycat_settings", "greycat_cache")

# Fake values for the variables that have no default: the plan never runs, nothing is called.
REQUIRED = {
    "organisation": "orga_00000000-0000-0000-0000-000000000001",
    "clever_token": "test-oauth-token",
    "clever_secret": "test-oauth-secret",
    "state_passphrase": "test-passphrase-0123456789",
    "code": {"repository": "https://git.example.test/greycat-clever-cloud.git",
             "commit": "0123456789abcdef0123456789abcdef01234567"},
}

# What the launcher says once every setting has passed, on a storage folder that is a file (run.sh).
PASSED = "is a file, or a link to something other than a folder: GC_STORE_DIR must name a folder: start-up stopped"

# A generated password, as the modules give each account: 48 characters, 36 different ones.
PASSWORD = "testgeneratedvalue0123456789abcdefghijklmnopqrstu"


# The bounds of one tofu command. The first init of a folder downloads its providers, unless an earlier tofu step of
# the run installed them; a console only evaluates. A test runs at most two inits and two consoles: their bounds add up
# to 290 s, under its own timeout (ROOT_TIMEOUT).
INIT_SECONDS = 120
CONSOLE_SECONDS = 25
ROOT_TIMEOUT = 2 * INIT_SECONDS + 2 * CONSOLE_SECONDS + 10


def tofu(folder, *arguments, stdin=None, seconds=CONSOLE_SECONDS):
    env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/verify-no-session-bus"}
    for name in [n for n in env if n.startswith(("TF_CLI_ARGS", "TF_CLI_CONFIG_FILE", "TOFU_CLI_CONFIG_FILE"))]:
        del env[name]
    done = subprocess.run(["tofu", *arguments, "-no-color"], cwd=folder, input=stdin, capture_output=True, text=True,
                          timeout=seconds, env=env)
    assert done.returncode == 0, (folder, arguments, done.stderr[-2000:])
    return done.stdout


def initialised(folder):
    """`folder`, with its modules and providers installed. Two tests of the same folder, in two pytest-xdist workers,
    wait for each other: each holds a lock on the folder itself while it initialises it, which leaves no file behind."""
    handle = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        tofu(folder, "init", "-backend=false", "-input=false", "-lockfile=readonly", seconds=INIT_SECONDS)
    finally:
        os.close(handle)
    return folder


def console(folder, expression, variables):
    """The value of `expression` in the root module of `folder`, given those of `variables` that it declares, as
    JSON."""
    declared = set(re.findall(r'^variable "([a-z_]+)"', "".join(p.read_text() for p in folder.glob("*.tf")), re.MULTILINE))
    with tempfile.NamedTemporaryFile("w", suffix=".tfvars.json", delete=False) as file:
        json.dump({k: v for k, v in variables.items() if k in declared}, file)
    try:
        # -lock=false: console only reads, and these folders hold no state, but it still takes the local state lock,
        # and two workers on the same module would refuse each other ("Error acquiring the state lock").
        out = tofu(folder, "console", "-lock=false", f"-var-file={file.name}",
                   stdin=f"jsonencode({expression})\n").strip()
    finally:
        os.unlink(file.name)
    assert out.startswith('"'), (folder, expression, out)
    return json.loads(json.loads(out))


def inputs_of(text, where, block):
    """The expressions that the module block `block` of the configuration `text`, read from `where`, gives to the inputs
    of ENVIRONMENT_INPUTS. Each is one line: an input written over several lines stops the test, rather than being left
    out of what the launcher reads."""
    found = re.search(rf'^module "{block}" {{\n(.*?)^}}', text, re.MULTILINE | re.DOTALL)
    assert found, f'{where} has no module block "{block}": update ROOTS'
    given = dict(re.findall(r"^  ([a-z_]+)\s+=(.*)$", found.group(1), re.MULTILINE))
    inputs = {}
    for name in ENVIRONMENT_INPUTS:
        if name not in given:
            continue
        expression = given[name].strip()
        opened = sum(expression.count(c) for c in "{[(")
        closed = sum(expression.count(c) for c in "}])")
        assert expression and opened == closed, (
            f'{where}, module "{block}": {name} is written over several lines; write it on one line, or read it here')
        inputs[name] = expression
    return inputs


def module_inputs(root, block):
    """The inputs of ENVIRONMENT_INPUTS that the module block `block` of the root `root` gives (inputs_of)."""
    text = "".join(path.read_text() for path in sorted((REPOSITORY / root).glob("*.tf")))
    return inputs_of(text, root, block)


def greycat_environment(root, block, module, target):
    """The environment that the module gives GreyCat for the root left at its defaults, passwords and storage aside."""
    inputs = module_inputs(root, block)
    assert "program" in inputs and "launcher" in inputs, (root, block, inputs)
    given = console(initialised(REPOSITORY / root),
                    "{" + ", ".join(f"{name} = {expression}" for name, expression in inputs.items()) + "}",
                    {**REQUIRED, "target": target})
    secret_free = ('nonsensitive({for k, v in local.greycat_environment : k => v '
                   'if !endswith(k, "_PASSWORD") && !contains(["CC_FS_BUCKET", "PROGRAM_AUTHENTICATION"], k)})')
    environment = console(initialised(MODULES[module]), secret_free,
                          {**REQUIRED, **{k: v for k, v in given.items() if v is not None}})
    return {k: v for k, v in environment.items() if v is not None}


def launcher_check(tmp_path, environment):
    """What the launcher says, and its exit code, when it reads `environment` with the adapter of the deployments."""
    (tmp_path / "scripts").mkdir()
    for name in ("run.sh", "lock.sh", "switch.sh", "alive.sh", "project.sh"):
        shutil.copy(LAUNCHER / name, tmp_path / "scripts" / name)
    (tmp_path / "storage").write_text("")
    passwords = {"GC_ADMIN_PASSWORD": PASSWORD}
    for account in environment.get("PROGRAM_ACCOUNTS", "").split():
        passwords[account.rsplit(":", 1)[1]] = PASSWORD
    env = {"PATH": os.environ["PATH"], **environment, **passwords, "GC_STORE_DIR": "storage"}
    done = subprocess.run(["bash", "scripts/run.sh"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    return done.returncode, done.stderr


# The first tofu init of a folder may download its providers: the bounds of INIT_SECONDS and CONSOLE_SECONDS.
@pytest.mark.timeout(ROOT_TIMEOUT)
@pytest.mark.parametrize("root,block,module,target", ROOTS, ids=[f"{r[0]}:{r[1]}" for r in ROOTS])
def test_the_default_settings_of_each_root_pass_the_launcher(tmp_path, root, block, module, target):
    environment = greycat_environment(root, block, module, target)
    assert environment.get("PROGRAM_ADMIN_ROLE") and environment.get("GC_CACHE"), environment
    code, said = launcher_check(tmp_path, environment)
    assert code == 1 and PASSED in said, (root, block, said)


def test_the_check_finds_a_setting_the_launcher_refuses(tmp_path):
    # 0 under a range that starts at 1: the setting the metrics example must never send.
    environment = {"PROGRAM_ADMIN_ROLE": "operator", "PROGRAM_PREFIXES": "METRICS_",
                   "PROGRAM_RANGES": "METRICS_BACKUP_HOURS:1:8760", "METRICS_BACKUP_HOURS": "0", "GC_CACHE": "1GB"}
    code, said = launcher_check(tmp_path, environment)
    assert code == 1 and PASSED not in said and "METRICS_BACKUP_HOURS must be a whole number from 1 to 8760" in said


@pytest.mark.parametrize("value,accepted", [("0", True), ("00", False), ("08", False), ("8760", True), ("8761", False)])
def test_a_range_that_starts_at_zero_takes_zero_and_no_leading_zero(tmp_path, value, accepted):
    # 0 under a range that starts at 0 is accepted: it is not a leading zero.
    environment = {"PROGRAM_ADMIN_ROLE": "operator", "PROGRAM_PREFIXES": "METRICS_",
                   "PROGRAM_RANGES": "METRICS_BACKUP_HOURS:0:8760", "METRICS_BACKUP_HOURS": value, "GC_CACHE": "1GB",
                   "PROGRAM_ACCOUNTS": "loader:loader:GC_LOADER_PASSWORD"}
    code, said = launcher_check(tmp_path, environment)
    assert code == 1 and (PASSED in said) == accepted, (value, said)


def test_the_check_reaches_its_end_with_settings_the_launcher_accepts(tmp_path):
    environment = {"PROGRAM_ADMIN_ROLE": "operator", "PROGRAM_PREFIXES": "METRICS_",
                   "PROGRAM_RANGES": "METRICS_BACKUP_HOURS:0:8760", "METRICS_BACKUP_HOURS": "24", "GC_CACHE": "1GB",
                   "PROGRAM_ACCOUNTS": "loader:loader:GC_LOADER_PASSWORD"}
    code, said = launcher_check(tmp_path, environment)
    assert code == 1 and PASSED in said, said


def test_the_inputs_are_read_whole_or_the_test_says_why():
    text = ('module "greycat" {\n  source = "./.."\n  launcher = { prefixes = ["A_"] }\n'
            '  program_settings = merge(\n    local.a,\n  )\n  accounts = local.accounts\n}\n')
    with pytest.raises(AssertionError, match='root has no module block "linux": update ROOTS'):
        inputs_of(text, "root", "linux")
    with pytest.raises(AssertionError, match="program_settings is written over several lines"):
        inputs_of(text, "root", "greycat")
    one_line = text.replace("merge(\n    local.a,\n  )", "merge(local.a)")
    assert inputs_of(one_line, "root", "greycat") == {
        "accounts": "local.accounts", "launcher": '{ prefixes = ["A_"] }', "program_settings": "merge(local.a)"}
