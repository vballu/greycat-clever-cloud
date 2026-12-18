"""Static checks of the repository, for what a plan with simulated providers cannot show.

examples/variables.tf starts with the module's variables.tf, without cellar_keys, and examples/main.tf passes every
other module variable to the module under the same name. examples/outputs.tf starts with every module output.
"""

import json
import re
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPOSITORY = ROOT.parents[2]


def documentation():
    """The README and every document of docs/, for what must appear, or never appear, anywhere in them."""
    return "\n".join(path.read_text() for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))])


def names(kind, text):
    return re.findall(rf'^{kind} "([a-z_]+)"', text, re.MULTILINE)


def block(name, text):
    return re.search(rf'^output "{name}" {{\n(.*?)^}}', text, re.MULTILINE | re.DOTALL).group(1)


CELLAR_KEYS = re.compile(r'^variable "cellar_keys" \{\n.*?^\}\n\n', re.MULTILINE | re.DOTALL)


def test_example_variables_start_with_the_module_variables():
    # cellar_keys is the exception: a bucket given as cellar may be shared, and keys passed with it would let destroy
    # empty it. The example takes the keys from dedicated_cellar only.
    module = (ROOT / "variables.tf").read_text()
    example = (ROOT / "examples" / "variables.tf").read_text()
    assert len(CELLAR_KEYS.findall(module)) == 1
    assert example.startswith(CELLAR_KEYS.sub("", module).rstrip("\n") + "\n")
    assert "cellar_keys" not in names("variable", example) and "var.cellar_keys" not in example


def test_example_passes_every_module_variable():
    variables = names("variable", (ROOT / "variables.tf").read_text())
    text = (ROOT / "examples" / "main.tf").read_text()
    start = text.index('module "oxigraph" {')
    module = text[start:text.index("\n}\n", start) + 3]
    passed = dict(re.findall(r"^\s+([a-z_]+)\s+=\s+(\S+)$", module, re.MULTILINE))
    # cellar and cellar_keys are the exceptions: the example can create a Cellar add-on of its own (dedicated_cellar),
    # and takes the keys from it only: a bucket given as cellar is never emptied by destroy.
    expected = {name: f"var.{name}" for name in variables}
    expected["cellar"] = expected["cellar_keys"] = None  # conditional expressions, checked below
    assert {name: passed.get(name) for name in variables} == expected
    assert ("  cellar              = var.dedicated_cellar ? { id = clevercloud_cellar.oxigraph[0].id, "
            "bucket = clevercloud_cellar_bucket.oxigraph[0].id } : var.cellar\n") in module
    assert ("  cellar_keys = var.dedicated_cellar ? {\n    host       = clevercloud_cellar.oxigraph[0].host\n"
            "    key_id     = clevercloud_cellar.oxigraph[0].key_id\n"
            "    key_secret = clevercloud_cellar.oxigraph[0].key_secret\n  } : null\n") in module
    assert "var.cellar_keys" not in text


def test_example_returns_every_module_output_with_the_same_sensitivity():
    module = (ROOT / "outputs.tf").read_text()
    example = (ROOT / "examples" / "outputs.tf").read_text()
    assert names("output", example)[:len(names("output", module))] == names("output", module)
    for name in names("output", module):
        assert ("sensitive = true" in block(name, example)) == ("sensitive   = true" in block(name, module)), name


def test_secrets_are_sensitive_outputs():
    module = (ROOT / "outputs.tf").read_text()
    for name in ("password", "restic_password"):
        assert "sensitive   = true" in block(name, module), name
    assert "sensitive   = true" in block("cellar_access", (ROOT / "examples" / "outputs.tf").read_text())


def test_example_state_is_encrypted_and_enforced():
    versions = (ROOT / "examples" / "versions.tf").read_text()
    assert versions.count("enforced = true") == 2


def test_scripts_are_executable():
    for path in ROOT.glob("clevercloud/*.sh"):
        assert path.stat().st_mode & stat.S_IXUSR, path.name


def test_the_module_has_no_scheduled_task_of_its_own():
    """Clever Cloud reads clevercloud/cron.json at the root of the repository only: a cron.json in this folder would
    never run. The scheduled job of the repository runs backup.sh (test_scripts.py)."""
    assert not (ROOT / "clevercloud" / "cron.json").exists()
    assert json.loads((REPOSITORY / "clevercloud" / "cron.json").read_text()) == [
        "*/10 * * * * /usr/bin/flock -n /tmp/greycat-cron.lock $ROOT/deploy/linux/clevercloud/cron.sh"]
    assert '    SCENARIO_ROLE = "oxigraph"\n' in (ROOT / "main.tf").read_text()


def test_the_fs_bucket_is_mounted_where_the_scripts_check_it():
    """run.sh and backup.sh keep the store in data/ of this folder, so the FS Bucket is mounted there, never on data/
    at the root of the repository. CC_FS_BUCKET is a path from the root of the repository: the mount is this folder, from
    that root, then the folder that common.sh declares."""
    main = (ROOT / "main.tf").read_text()
    mount = re.search(r'^OXIGRAPH_MOUNT="([a-z]+)"$', (ROOT / "clevercloud" / "common.sh").read_text(), re.MULTILINE)
    assert f'  folder = "{ROOT.relative_to(REPOSITORY).as_posix()}"\n' in main
    assert f'  mount = "/${{local.folder}}/{mount.group(1)}"\n' in main
    assert '    CC_FS_BUCKET           = "${local.mount}:${clevercloud_fsbucket.oxigraph.host}"\n' in main


def test_every_command_of_the_application_is_a_path_from_the_root_of_the_repository():
    """With APP_FOLDER set, the platform runs the run command in that folder but CC_PRE_RUN_HOOK from the root of the
    repository, where ./clevercloud/prerun.sh does not exist. The application has no APP_FOLDER, and every command
    is a path from the root of the repository, as in deploy/linux."""
    main = (ROOT / "main.tf").read_text()
    application = main.split('resource "clevercloud_linux" "oxigraph" {', 1)[1].split("\n}\n")[0]
    assert "app_folder" not in application and "APP_FOLDER" not in application
    folder = ROOT.relative_to(REPOSITORY).as_posix()
    commands = re.findall(r'^\s+(\w+)\s+= "\./([^"]+)"$', application, re.MULTILINE)
    assert {name for name, _ in commands} == {"run_command", "pre_run"}
    for name, command in commands:
        path = REPOSITORY / command.replace("${local.folder}", folder)
        assert command.startswith("${local.folder}/clevercloud/") and path.is_file(), (name, command)
        assert path.stat().st_mode & stat.S_IXUSR, (name, command)
    # each script moves to its own folder, whatever folder the platform starts it from
    for name in ("prerun.sh", "run.sh", "backup.sh"):
        assert '\ncd "$(dirname "$0")' in (ROOT / "clevercloud" / name).read_text(), name


def test_every_path_of_another_folder_of_the_repository_exists():
    """The checks of the code and the Network Group are those of deploy/linux: a path that does not lead there would
    stop the plan, or the init, of every installation."""
    main = (ROOT / "main.tf").read_text()
    paths = re.findall(r'"(?:\$\{path\.module\}/)?(\.\./\.\./\.\./[^"]+)"', main)
    assert sorted(paths) == ["../../../deploy/linux/modules/network-group", "../../../deploy/linux/scripts/stack.py"]
    for path in paths:
        assert (ROOT / path).exists(), path


def test_the_head_of_the_repository_is_never_deployed():
    """The HEAD of a branch is never deployed: a push to that repository would change the scripts that run next to
    the secrets at the next apply. code.commit is required, and it must be the commit of the module code that makes
    the plan."""
    main = (ROOT / "main.tf").read_text()
    assert "    commit               = data.external.source_commit.result.commit\n" in main
    assert "      condition     = self.result.commit == local.code.commit\n" in main
    variable = (ROOT / "variables.tf").read_text().split('variable "code" {', 1)[1].split("\n}\n")[0]
    assert "\n  default " not in variable and "    commit         = string\n" in variable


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


def test_the_guards_exist_before_the_application_writes_and_refuse_destroy_before_anything_goes():
    """A guard that depended on the application would be missing after a first apply that stopped once Oxigraph had
    written to the FS Bucket, and destroy would delete the store. data_guard comes before the application, after the
    bucket, the passwords, the Network Group and the emptying of the Cellar bucket; application_guard comes after the
    application, so that destroy stops on it before anything is deleted."""
    edges = graph()
    application = "clevercloud_linux.oxigraph"
    data = needs(edges, "terraform_data.data_guard")
    assert "terraform_data.data_guard" in needs(edges, application)
    assert application not in data
    assert {"clevercloud_fsbucket.oxigraph", "random_password.gate", "random_password.restic", "module.network_group",
            "terraform_data.cellar_bucket_emptying"} <= data
    assert application in needs(edges, "terraform_data.application_guard")
    # nothing depends on application_guard: destroy deletes it before everything else
    assert [address for address, others in edges.items() if "terraform_data.application_guard" in others] == []
    main = (ROOT / "main.tf").read_text()
    for guard in ("data_guard", "application_guard"):
        body = main.split(f'resource "terraform_data" "{guard}" {{', 1)[1].split("\n}\n")[0]
        assert "input            = tostring(var.force_destroy_data)" in body or \
            "input = tostring(var.force_destroy_data)" in body, guard
        assert "when    = destroy" in body and '[ \\"$FORCE_DESTROY\\" = true ] ||' in body, guard


def test_the_dedicated_bucket_is_emptied_after_the_application_and_only_past_the_guard():
    """Cellar refuses to delete a bucket that holds data, so destroy of a dedicated Cellar that holds backups needs
    the bucket emptied first. The emptying step runs once the application is deleted, and once the data guard has
    let destroy through."""
    edges = graph()
    assert "terraform_data.cellar_bucket_emptying" in needs(edges, "terraform_data.data_guard")
    assert "terraform_data.data_guard" in needs(edges, "clevercloud_linux.oxigraph")
    main = (ROOT / "main.tf").read_text()
    emptying = main.split('resource "terraform_data" "cellar_bucket_emptying" {', 1)[1].split("\n}\n")[0]
    assert "when    = destroy" in emptying and '\\"$STACK\\" empty-bucket' in emptying
    assert "FORCE_DESTROY     = self.input.force_destroy" in emptying


def test_readme_asks_for_the_python_that_stack_needs():
    stack = (REPOSITORY / "deploy" / "linux" / "scripts" / "stack.py").read_text()
    assert "PYTHON_MIN = (3, 13)" in stack
    assert "| Python | 3.13 or later |" in (ROOT / "README.md").read_text()


def test_requirements_are_pinned_with_hashes():
    lines = (ROOT / "clevercloud" / "requirements.txt").read_text().splitlines()
    packages = [line for line in lines if re.match(r"^[a-z]", line)]
    assert packages and all(re.match(r"^[a-z0-9_.-]+==[0-9][^ ]* \\$", line) for line in packages), packages
    assert sum("--hash=sha256:" in line for line in lines) >= len(packages)


def test_the_release_default_is_the_same_in_the_module_and_the_scripts_tests():
    module = (ROOT / "variables.tf").read_text()
    assert 'version = "0.5.13"' in module
    assert "05f54af6d7ebd73888a600bcf25017ef304c51726428f6dae10d32e9185618be" in module


def command_lines(path):
    """The lines of a script or workflow, without its comments."""
    return [line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")]


def test_every_curl_has_a_deadline():
    """Downloads and the start probe have a total deadline: a stalled server never holds the deployment or the job."""
    files = sorted(ROOT.glob("clevercloud/*.sh"))
    calls = [(path.name, line) for path in files for line in command_lines(path) if re.search(r"(^|[\s(])curl\s", line)]
    assert len(calls) >= 2, calls  # prerun.sh and run.sh
    assert [call for call in calls if "--max-time" not in call[1]] == []


def test_the_first_query_stops_with_a_message_when_there_is_no_public_address():
    """OpenTofu keeps no output whose value is null, so tofu output fails when there is no public address: the guard
    tests tofu output itself, and curl never runs against /query."""
    blocks = re.findall(r"```(?:bash|sh)\n(.*?)```", (ROOT / "README.md").read_text(), re.DOTALL)
    assert [block for block in blocks if re.search(r"(=|==) *null\b", block)] == []
    assert any('if ! url="$(tofu output -raw oxigraph_url 2>/dev/null)"; then' in block and '"$url/query"' in block
               for block in blocks)


def test_the_documentation_never_puts_a_password_on_a_curl_command_line():
    """A password passed by `curl -u` can be read by any process of the machine in the process list: the query
    example passes it through the standard input of curl (`--config -`)."""
    blocks = re.findall(r"```(?:bash|sh)\n(.*?)```", documentation(), re.DOTALL)
    commands = [block for block in blocks if re.search(r"(^|[\s|(])curl\s", block)]
    assert commands, "the documentation shows how to query the endpoint with curl"
    assert any(re.search(r"(^|[\s|(])curl\s", block)
               for block in re.findall(r"```(?:bash|sh)\n(.*?)```", (ROOT / "README.md").read_text(), re.DOTALL))
    for command in commands:
        assert not re.search(r"\scurl\s(.*\s)?(-u|--user)[\s=]", " " + command.replace("\\\n", " ")), command
        assert "tofu output -raw password" not in command or "curl --config - " in command, command


def slug(heading):
    """The anchor that the forge gives a heading: lower case, punctuation dropped, spaces as hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def test_every_link_of_the_documentation_leads_somewhere():
    # The README sends each subject to a document of docs/: a renamed file or heading would leave a dead link.
    paths = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    assert {path.name for path in paths} >= {"README.md", "settings.md", "operations.md", "how-it-works.md"}
    for path in paths:
        text = path.read_text()
        for target in re.findall(r"\]\(([^)\s]+)\)", text):
            if target.startswith("https://"):
                continue
            file, _, anchor = target.partition("#")
            linked = (path.parent / file).resolve() if file else path
            assert linked.is_file(), (path.name, target)
            if anchor:
                headings = re.findall(r"^#+ (.+)$", linked.read_text(), re.MULTILINE)
                assert anchor in {slug(h) for h in headings}, (path.name, target)


def test_every_folded_block_renders_its_markdown():
    # The forge renders the tables and code inside <details> only after a blank line.
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]:
        text = path.read_text()
        assert text.count("<details>") == text.count("</details>"), path.name
        assert text.count("<details>") == text.count("<summary>"), path.name
        for after in re.findall(r"</summary>\n(.*)\n", text):
            assert after.strip() == "", path.name
        for before in re.findall(r"\n(.*)\n *</details>", text):
            assert before.strip() == "", path.name


MERMAID_LABEL = re.compile(r'"([^"]*)"|[\[(|]([^\[\]()|"]*)')


def test_no_mermaid_label_starts_like_a_numbered_list():
    # Mermaid 11 reads a label that starts with a number, a dot and a space as a Markdown list, and shows
    # "Unsupported markdown: list" in place of the label.
    blocks = [block for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
              for block in re.findall(r"```mermaid\n(.*?)```", path.read_text(), re.DOTALL)]
    labels = [quoted or bare for block in blocks for quoted, bare in MERMAID_LABEL.findall(block)]
    assert [label for label in labels if re.match(r"^\d+\. ", label.strip())] == []


def test_no_dash_other_than_the_hyphen():
    """The repository uses colons, commas and parentheses, never an en dash or an em dash (U+2013, U+2014)."""
    dashes = (chr(0x2013), chr(0x2014))
    for path in ROOT.rglob("*"):
        if path.is_file() and not {".git", ".terraform", "__pycache__", ".pytest_cache"} & set(path.parts):
            text = path.read_bytes().decode("utf-8", errors="ignore")
            assert not any(dash in text for dash in dashes), path
