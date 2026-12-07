"""project.sh, the adapter that hands the PROGRAM_* settings of a deployment (deploy/linux, deploy/cke) to the
launcher as its PROJECT_ declarations (README.md, "The launcher contract")."""
import os
import subprocess

from conftest import LAUNCHER

# Every declaration of the launcher, and the setting of the deployment that project.sh hands over to it.
DECLARATIONS = {
    "PROJECT_ACCOUNTS": "PROGRAM_ACCOUNTS", "PROJECT_ADMIN_ROLE": "PROGRAM_ADMIN_ROLE",
    "PROJECT_START_CHECK": "PROGRAM_START_CHECK", "PROJECT_PREFIXES": "PROGRAM_PREFIXES",
    "PROJECT_CEILINGS": "PROGRAM_CEILINGS", "PROJECT_RANGES": "PROGRAM_RANGES",
    "PROJECT_BUILD_HOOK": "PROGRAM_BUILD_HOOK", "PROJECT_CHECKSUMS_FILE": "PROGRAM_CHECKSUMS_FILE",
    "PROJECT_FILES_ON_STORE": "PROGRAM_FILES_ON_STORE",
    "PROJECT_WARM_UP_FUNCTION": "PROGRAM_WARM_UP_FUNCTION", "PROJECT_WARM_UP_ARGUMENTS": "PROGRAM_WARM_UP_ARGUMENTS",
    "PROJECT_WARM_UP_ACCOUNT": "PROGRAM_WARM_UP_ACCOUNT", "PROJECT_WARM_UP_PASSWORD": "PROGRAM_WARM_UP_PASSWORD",
    "PROJECT_WARM_UP_FILE": "PROGRAM_WARM_UP_FILE", "PROJECT_SETTINGS": "PROGRAM_SETTING_NAMES",
    "PROJECT_SECRETS": None, "PROJECT_BACKUPS": None,
}


def project(**env):
    """The PROJECT_ variables that project.sh sets, by name."""
    script = 'source "$1"; for n in $(compgen -v | grep "^PROJECT_"); do printf "%s=%s\\n" "$n" "${!n}"; done'
    run = subprocess.run(["bash", "-c", script, "project", str(LAUNCHER / "project.sh")],
                         capture_output=True, text=True, env={"PATH": os.environ["PATH"], **env}, timeout=20)
    assert run.returncode == 0 and run.stderr == "", run.stderr
    return dict(line.split("=", 1) for line in run.stdout.splitlines())


def test_project_declares_only_what_the_launcher_knows():
    assert set(project()) == set(DECLARATIONS)


def test_project_takes_the_neutral_values_of_the_launcher_by_default():
    declared = project()
    # PROJECT_ADMIN_ROLE has no default: empty, the launcher stops. The deployments always set it (admin_role).
    assert {n: v for n, v in declared.items() if v} == {
        "PROJECT_FILES_ON_STORE": "0", "PROJECT_BACKUPS": "1", "PROJECT_SETTINGS": "GC_BACKUPS_MAX "}
    assert declared["PROJECT_ADMIN_ROLE"] == ""


def test_project_hands_over_every_setting_of_the_deployment_unchanged():
    given = {setting: f"value of {setting}" for setting in DECLARATIONS.values() if setting}
    declared = project(**given)
    for name, setting in DECLARATIONS.items():
        if setting == "PROGRAM_SETTING_NAMES":
            assert declared[name] == f"GC_BACKUPS_MAX value of {setting}"
        elif setting:
            assert declared[name] == f"value of {setting}", name
