"""Static checks of the module, for what a plan with simulated providers cannot show."""

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = ROOT.parent.parent


def names(kind, text):
    return re.findall(rf'^{kind} "([a-z_]+)"', text, re.MULTILINE)


def block(text, name):
    return re.search(rf'^output "{name}" {{\n(.*?)^}}', text, re.MULTILINE | re.DOTALL).group(1)


def variable_block(text, name):
    return re.search(rf'^variable "{name}" {{\n(.*?)^}}', text, re.MULTILINE | re.DOTALL).group(1)


def test_secrets_are_sensitive_outputs():
    module = (ROOT / "outputs.tf").read_text()
    for name in ("admin_password", "account_passwords", "restic_password"):
        assert "sensitive   = true" in block(module, name), name


def test_no_password_variable():
    # The module generates every password. backup_repository_password alone is given: the password of a restic
    # repository that already exists, such as that of an earlier installation in an S3 bucket of its own.
    for name in names("variable", (ROOT / "variables.tf").read_text()):
        assert "password" not in name or name == "backup_repository_password", name


def test_the_code_deployed_is_required_and_sensitive():
    # Without code.commit, the module would deploy whatever the checkout holds, with no second check. OpenTofu itself
    # refuses a missing value, before any validation: tofu test cannot expect that refusal. code carries the read
    # token of the repository.
    block_text = variable_block((ROOT / "variables.tf").read_text(), "code")
    assert not re.search(r"^\s+default\s+=", block_text, re.MULTILINE)
    assert "commit         = string" in block_text and "sensitive = true" in block_text


def test_the_keys_and_the_password_of_the_backup_repository_are_sensitive():
    text = (ROOT / "variables.tf").read_text()
    for name in ("backup_repository_key_id", "backup_repository_key_secret", "backup_repository_password"):
        assert "sensitive   = true" in variable_block(text, name), name


def test_the_halves_of_the_scheduled_job_start_from_a_bash_that_reads_no_startup_file():
    # Without SHLVL, which env -i removes, a bash -c whose input is a socket reads ~/.bashrc of the account, found by
    # the account database since HOME is not set yet: what it exports would reach the half. The kept values go as plain
    # strings, never with the attributes that declare -p carries (declare -i would evaluate the value as arithmetic).
    text = (ROOT / "clevercloud" / "cron.sh").read_text()
    assert "exec env -i \"$BASH\" --norc --noprofile -c '. /dev/fd/3; exec 3<&-; exec \"$0\"'" in text
    assert "printf 'export %s=%q\\n' \"$run_name\" \"${!run_name}\"" in text
    assert "declare -p" not in text


def test_cron_json_is_at_the_root_of_the_repository_and_calls_the_role_dispatcher():
    # Clever Cloud reads clevercloud/cron.json at the root of the application, the repository root here: the module
    # sets no APP_FOLDER.
    lines = json.loads((REPOSITORY / "clevercloud" / "cron.json").read_text())
    assert lines == ["*/10 * * * * /usr/bin/flock -n /tmp/greycat-cron.lock $ROOT/deploy/linux/clevercloud/cron.sh"]
    script = REPOSITORY / "deploy" / "linux" / "clevercloud" / "cron.sh"
    assert script.read_text().startswith("#!/bin/bash -l\n") and script.stat().st_mode & 0o111


def test_the_applications_build_and_start_from_the_root_of_the_repository():
    for name in ("greycat.tf", "backup.tf"):
        for command in re.findall(r'^  (?:build|run)_command\s+= "([^"]+)"$', (ROOT / name).read_text(), re.MULTILINE):
            assert command.startswith("./deploy/linux/clevercloud/"), (name, command)
            assert (REPOSITORY / command).is_file(), command
    text = (ROOT / "greycat.tf").read_text() + (ROOT / "backup.tf").read_text()
    assert text.count('CC_FS_BUCKET = "/deploy/linux/store:${clevercloud_fsbucket.store.host}"') == 2


def test_every_script_is_executable_and_stops_at_the_first_error():
    for path in sorted((ROOT / "clevercloud").glob("*.sh")):
        assert path.stat().st_mode & 0o111, path.name
        if path.name != "common.sh":
            assert "\nset -euo pipefail\n" in path.read_text(), path.name


def test_greycat_environment_has_no_name_the_launcher_refuses():
    # The launcher refuses unknown GC_ and GREYCAT_ settings, and reads its declarations (PROJECT_) from project.sh
    # alone: the module's own settings use other prefixes. The password of each account is the setting that
    # PROGRAM_ACCOUNTS names for it.
    text = (ROOT / "greycat.tf").read_text() + (ROOT / "main.tf").read_text()
    own = re.findall(r"^\s+([A-Z][A-Z0-9_]+)\s+=", text, re.MULTILINE)
    assert {n for n in own if n.startswith(("GC_", "GREYCAT_", "PROJECT_"))} == {"GC_CACHE", "GC_ADMIN_PASSWORD"}
    assert '"GC_${upper(a)}_PASSWORD"' in text and '"${a}:${r}:GC_${upper(a)}_PASSWORD"' in text


def graph():
    """The dependencies of the module, as OpenTofu reads them: for each resource, data source and module call, the
    addresses that its body references, depends_on included."""
    text = "".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
    blocks = {}
    for kind, label, body in re.findall(r'^(resource|data|module) ((?:"\w+" ?)+)\{\n(.*?)^\}', text,
                                        re.MULTILINE | re.DOTALL):
        names = re.findall(r'"(\w+)"', label)
        address = {"resource": ".".join(names), "data": "data." + ".".join(names), "module": "module." + names[0]}[kind]
        blocks[address] = body
    return {address: {other for other in blocks if other != address
                      and re.search(rf"(?<![\w.]){re.escape(other)}(?!\w)", body)}
            for address, body in blocks.items()}


def needs(edges, address):
    """Every address that address depends on, directly or not: OpenTofu creates them before it, destroys them after."""
    found, todo = set(), [address]
    while todo:
        for other in edges[todo.pop()]:
            if other not in found:
                found.add(other)
                todo.append(other)
    return found


def test_the_guards_exist_before_any_application_and_refuse_destroy_before_anything_goes():
    # Each pair holds two guards: one that every application depends on, created before any write, so that destroy
    # never deletes the FS Bucket after a first apply that stopped once GreyCat had written to the store; and one that
    # depends on the applications, which destroy reaches before anything else, so that it refuses before deleting them.
    edges = graph()
    applications = {a for a in edges if a.startswith("clevercloud_linux.")}
    assert applications == {"clevercloud_linux.greycat", "clevercloud_linux.backup"}
    for application in applications:
        assert "terraform_data.data_guard" in needs(edges, application), application
    assert not applications & needs(edges, "terraform_data.data_guard")
    assert {"clevercloud_fsbucket.store", "random_password.admin", "random_password.account",
            "module.network_group"} <= needs(edges, "terraform_data.data_guard")
    # The backup Cellar add-on: its guard comes before the backup application, and its emptying after the guard.
    assert "terraform_data.backup_guard" in needs(edges, "clevercloud_linux.backup")
    assert "clevercloud_linux.backup" not in needs(edges, "terraform_data.backup_guard")
    assert {"terraform_data.backup_bucket_emptying", "clevercloud_cellar_bucket.backup", "random_password.restic"} <= needs(
        edges, "terraform_data.backup_guard")
    # The guards that destroy reaches first: nothing depends on them, and they depend on every application, so on
    # everything that the applications need.
    holders = {"clevercloud_fsbucket.store", "module.network_group", "random_password.admin", "random_password.account",
               "clevercloud_cellar.backup", "clevercloud_cellar_bucket.backup", "terraform_data.backup_bucket_emptying",
               "terraform_data.data_guard", "terraform_data.backup_guard", *applications}
    assert holders <= needs(edges, "terraform_data.applications_guard")
    assert "clevercloud_linux.backup" in needs(edges, "terraform_data.backup_application_guard")
    for first in ("terraform_data.applications_guard", "terraform_data.backup_application_guard"):
        assert not [a for a in edges if first in needs(edges, a)], first
    text = "".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
    for guard in ("data_guard", "applications_guard", "backup_guard", "backup_application_guard"):
        body = re.search(rf'^resource "terraform_data" "{guard}" {{\n(.*?)^}}', text, re.MULTILINE | re.DOTALL).group(1)
        assert "input" in body and "tostring(var.force_destroy_data)" in body, guard
        assert 'when    = destroy' in body and '[ \\"$FORCE_DESTROY\\" = true ] ||' in body, guard


def test_the_module_configures_no_provider():
    # A module with its own provider block cannot be called with count: the roots configure the providers.
    for path in [*ROOT.glob("*.tf"), *ROOT.glob("modules/*/*.tf")]:
        assert not re.search(r'^provider "', path.read_text(), re.MULTILINE), path.name


# --- The root configuration of standalone/, the module deployed alone ---------------------------------------------------

STANDALONE = ROOT / "standalone"
# The variables whose default, in standalone/, is the program of examples/hello and its declarations.
DEFAULT_PROGRAM = ("program", "accounts", "admin_role", "launcher", "program_settings")


def without_defaults(text, variables):
    """The text with the default line of each of these variables removed."""
    for name in variables:
        body = variable_block(text, name)
        text = text.replace(body, re.sub(r"^  default\s+= .*\n", "", body, flags=re.MULTILINE))
    return text


def test_the_standalone_variables_start_with_the_module_variables():
    # A copy, unchanged but for the defaults of the program: a check added to the module reaches the root too.
    module = (ROOT / "variables.tf").read_text()
    standalone = (STANDALONE / "variables.tf").read_text()
    assert without_defaults(standalone, DEFAULT_PROGRAM).startswith(without_defaults(module, DEFAULT_PROGRAM).rstrip("\n") + "\n")
    assert names("variable", standalone) == [*names("variable", module), "state_passphrase"]


def test_the_default_program_of_standalone_is_examples_hello_with_its_declarations():
    hello = (REPOSITORY / "examples" / "hello" / "main.tf").read_text()
    declared = dict(re.findall(r"^  ([a-z_]+)\s+= (\{.*\}|\"[a-z]+\")$", hello[:hello.index("\n}\n")], re.MULTILINE))
    standalone = (STANDALONE / "variables.tf").read_text()
    defaults = {name: re.search(r"^  default\s+= (.*)$", variable_block(standalone, name), re.MULTILINE).group(1)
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
        assert ("sensitive = true" in block(standalone, name)) == ("sensitive   = true" in block(module, name)), name


def test_the_standalone_state_is_encrypted_and_enforced():
    versions = (STANDALONE / "versions.tf").read_text()
    assert versions.count("enforced = true") == 2
    assert "passphrase = var.state_passphrase" in versions and re.search(r'^provider "clevercloud" \{', versions, re.MULTILINE)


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


def test_every_download_is_bounded_in_time():
    # A curl without --max-time can wait without end on a server that stops answering.
    paths = [*(ROOT / "clevercloud").glob("*.sh"), *ROOT.glob("scripts/*.py")]
    calls = [(path.name, line.strip()) for path in paths for line in path.read_text().splitlines()
             if re.search(r"\bcurl\s+-|\"curl\",", line)]
    assert len(calls) >= 2, calls
    assert [call for call in calls if "--max-time" not in call[1]] == []


def test_every_git_command_of_the_build_is_bounded_in_time():
    text = (ROOT / "clevercloud" / "common.sh").read_text()
    assert "timeout 600 env -u GIT_DIR" in text
    for path in (ROOT / "clevercloud").glob("*.sh"):
        for line in path.read_text().splitlines():
            assert not re.match(r"\s*git (fetch|clone|ls-remote)", line), (path.name, line)


def test_the_send_bound_is_declared_once_by_the_module():
    # The 6 hours of the send have one source, backup.send_timeout_hours: no script holds its own.
    text = (ROOT / "variables.tf").read_text()
    assert "send_timeout_hours   = optional(number, 6)" in variable_block(text, "backup")
    assert "BACKUP_SEND_TIMEOUT_HOURS   = tostring(var.backup.send_timeout_hours)" in (ROOT / "backup.tf").read_text()
    scripts = {path.name: path.read_text() for path in (ROOT / "clevercloud").glob("*.sh")}
    assert not [name for name, script in scripts.items() if "21600" in script]
    assert "BACKUP_SEND_TIMEOUT_HOURS" in scripts["cron.sh"]
    assert '"$send_seconds" backup ' in scripts["backup-send.sh"]


def test_the_reserved_prefixes_are_one_list():
    # launcher.prefixes and program_settings refuse the same prefixes, LOCK_ included: one local holds them, read by
    # both validations.
    text = (ROOT / "variables.tf").read_text()
    listed = re.search(r"^  reserved_prefixes = \[(.*)\]$", text, re.MULTILINE).group(1)
    prefixes = re.findall(r'"([A-Z]+_)"', listed)
    assert "LOCK_" in prefixes and len(prefixes) == len(set(prefixes))
    assert text.count("local.reserved_prefixes") == 2
    assert "!contains(local.reserved_prefixes, p)" in variable_block(text, "launcher")
    assert "for p in local.reserved_prefixes : startswith(k, p)" in variable_block(text, "program_settings")


def test_the_instance_size_pattern_is_written_once():
    # One pattern of the instance sizes, read by three validations: a size added to one alone would pass every test.
    text = (ROOT / "variables.tf").read_text()
    assert text.count("pico") == 1
    assert re.search(r'^  instance_size_pattern\s+= "\^\(pico\|nano\|XS\|S\|M\|L\|XL\|\[2-9\]XL\)\$"', text, re.MULTILINE)
    for name in ("greycat_flavor", "greycat_build_flavor", "backup"):
        assert "regex(local.instance_size_pattern, " in variable_block(text, name), name


def test_no_pattern_is_written_twice_in_the_variables():
    # A form that several validations check is a local of the Patterns section, written once and read by each of them.
    text = (ROOT / "variables.tf").read_text()
    literals = re.findall(r'regex\("((?:[^"\\]|\\.)*)"', text)
    assert [p for p in set(literals) if literals.count(p) > 1] == []
    patterns = dict(re.findall(r'^  ([a-z_]+_pattern)\s+= "((?:[^"\\]|\\.)*)"', text, re.MULTILINE))
    for name, pattern in patterns.items():
        assert text.count(f'"{pattern}"') == 1, name
        assert text.count(f"local.{name}") >= 2, name


def test_the_folders_that_hold_no_program_are_one_list_in_the_plan_and_the_build():
    # The plan and the build refuse the same folders: a folder refused by one alone would pass the plan and fail the
    # build, or the reverse.
    planned = re.search(r'!contains\(\[([^\]]*)\], split\("/", var\.program\.folder\)\[0\]\)',
                        variable_block((ROOT / "variables.tf").read_text(), "program")).group(1)
    built = re.search(r'^\s+([^ )]+)\) die "PROGRAM_FOLDER \\"\$folder\\" is not a folder of a program',
                      (ROOT / "clevercloud" / "build.sh").read_text(), re.MULTILINE).group(1)
    assert re.findall(r'"([^"]+)"', planned) == built.split("|") == [".", "deploy", "scripts", "tests", "docs"]


def test_the_restic_release_is_checked_by_one_pattern():
    # The plan and the build accept the same restic versions, 0.17 or later: one pattern for both.
    text = variable_block((ROOT / "variables.tf").read_text(), "restic_release")
    planned = re.search(r'regex\("(\^0[^"]+)", var\.restic_release\.version\)', text).group(1).replace("\\\\", "\\")
    build = (ROOT / "clevercloud" / "build.sh").read_text()
    assert f'[[ "$RESTIC_VERSION" =~ {planned} ]]' in build


def test_the_scripts_read_no_setting_that_the_module_refuses():
    # No script reads GC_PORT, which the module refuses: the port is fixed by the platform, named once in
    # clevercloud/common.sh and once in main.tf.
    scripts = {path.name: path.read_text() for path in (ROOT / "clevercloud").glob("*.sh")}
    assert not [name for name, script in scripts.items() if "GC_PORT" in script]
    assert [name for name, script in scripts.items() if "8080" in script] == ["common.sh"]
    assert scripts["common.sh"].count("8080") == 1 and "\n  PLATFORM_PORT=8080 " in scripts["common.sh"]
    tf = {path.name: path.read_text() for path in ROOT.glob("*.tf")}
    assert [name for name, text in tf.items() if "8080" in text] == ["main.tf"]
    assert tf["main.tf"].count("8080") == 1 and "\n  platform_port = 8080\n" in tf["main.tf"]


# Settings that the scripts read with a default of their own, and why that default is no installation choice.
OWN_DEFAULTS = {
    "INSTANCE_NUMBER": "set by the platform; absent on a single instance",
    "TMPDIR": "the temporary folder of the system, /tmp when unset; the module never sets it",
}


def test_every_setting_read_with_a_default_is_a_test_setting():
    # A setting with a default in a script, never set by the module, is a value that no installation can choose. Those
    # that serve the tests carry _TEST, which every settings variable refuses.
    found = set()
    for path in (ROOT / "clevercloud").glob("*.sh"):
        found |= set(re.findall(r"\$\{([A-Z][A-Z0-9_]*):-[^}]+\}", path.read_text()))
    assert {name for name in found if "_TEST_" not in name} == set(OWN_DEFAULTS)
    assert found >= {"SCENARIO_TEST_HEALTH_PORT", "SCENARIO_TEST_HEALTH_BIND", "SCENARIO_TEST_RESTIC_DOWNLOAD_BASE"}


def test_greycat_waits_for_ready_except_for_a_maintenance_start():
    # The platform passes the deployment only once the accounts are set up, except for a maintenance start, which
    # never answers /ready. An empty GC_MAINTENANCE is a normal start for the launcher.
    text = (ROOT / "greycat.tf").read_text()
    assert 'CC_HEALTH_CHECK_PATH = lookup(var.greycat_settings, "GC_MAINTENANCE", "") != "" ? null : "/ready"' in text


# --- The shell blocks of docs/restore.md, run as an operator runs them ------------------------------------------------

def restore_steps():
    """docs/restore.md up to the restore from an S3 bucket of your own: what to read first, then the six steps."""
    text = (ROOT / "docs" / "restore.md").read_text()
    return text[:text.index("\n## Restore from an S3 bucket of your own\n")]


def shell_block(steps, first_line):
    """The bash block of the restore steps that starts with first_line, unindented."""
    blocks = re.findall(r"^   ```bash\n(.*?)^   ```\n", steps, re.MULTILINE | re.DOTALL)
    (found,) = [b for b in blocks if b.startswith("   " + first_line)]
    return "".join(line[3:] + "\n" for line in found.splitlines())


def run_block(text, folder):
    return subprocess.run(["bash", "-c", text], cwd=folder, capture_output=True, text=True, timeout=30)


def store(folder, *folders):
    """store/ in folder, with each name a folder; a name ending in /data also holds a file."""
    for name in folders:
        path = folder / "store" / name
        path.mkdir(parents=True, exist_ok=True)
        if name.endswith("/data"):
            (path / "file").write_text(name)


def test_the_restore_steps_never_move_the_store_into_an_earlier_folder(tmp_path):
    # mv into an existing store/gcdata.before-restore puts the store inside it instead of renaming it.
    steps_block = shell_block(restore_steps(), "if [ ! -e store/gcdata.before-restore ]; then")
    first, again, left = tmp_path / "first", tmp_path / "again", tmp_path / "left"
    store(first, "gcdata/data")
    assert run_block(steps_block, first).returncode == 0
    assert (first / "store" / "gcdata.before-restore" / "data" / "file").exists()
    assert not (first / "store" / "gcdata").exists()
    # A failed attempt: store/gcdata empty, the store set aside is the only copy, and must be kept.
    store(again, "gcdata", "gcdata.before-restore/data")
    run = run_block(steps_block, again)
    assert "Keep it, and go on to step 3." in run.stdout
    assert (again / "store" / "gcdata.before-restore" / "data" / "file").exists()
    assert list((again / "store" / "gcdata").iterdir()) == []
    # A restore that succeeded, with step 6 not done: nothing moves, the operator checks first.
    store(left, "gcdata/data", "gcdata.before-restore/data")
    run = run_block(steps_block, left)
    assert "check it, remove it as in step 6 once it is no longer needed" in run.stdout
    assert (left / "store" / "gcdata" / "data" / "file").exists()
    assert not (left / "store" / "gcdata.before-restore" / "gcdata").exists()


def test_the_restore_steps_give_up_by_putting_the_store_set_aside_back(tmp_path):
    steps_block = shell_block(restore_steps(), "rm -rf store/gcdata.restoring")
    failed, filled = tmp_path / "failed", tmp_path / "filled"
    store(failed, "gcdata", "gcdata.restoring", "gcdata.before-restore/data")
    assert run_block(steps_block, failed).returncode == 0
    assert (failed / "store" / "gcdata" / "data" / "file").exists()
    assert sorted(p.name for p in (failed / "store").iterdir()) == ["gcdata"]
    # store/gcdata holds data: rmdir refuses, and nothing is moved.
    store(filled, "gcdata/data", "gcdata.before-restore/data")
    assert run_block(steps_block, filled).returncode != 0
    assert (filled / "store" / "gcdata" / "data" / "file").exists()
    assert (filled / "store" / "gcdata.before-restore" / "data" / "file").exists()
