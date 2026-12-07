"""Project declarations (PROJECT_) come only from scripts/project.sh, never from the environment.

Without this rule, an exported PROJECT_ variable that project.sh does not set would be taken as a declaration:
`PROJECT_ACCOUNTS='intruder:admin:…'` set on the application would declare an account with the admin role,
`PROJECT_ZZZ=1` would go through without a stop, against the contract (README.md, "The launcher contract"), and
`install_greycat.sh` would read `PROJECT_CHECKSUMS_FILE` from the environment.
Expected: `run.sh`, `build.sh` and `install_greycat.sh` refuse to start, naming the variable, before they read
project.sh and before they launch anything. The tests for `build.sh` and `install_greycat.sh` live in their own test
files (test_build.py, test_install_greycat.py), with their test installations.
"""
import pytest

from test_run import LONG, app, refused_at_start  # noqa: F401

SAID = "is in the environment: a PROJECT_ declaration comes only from scripts/project.sh"


@pytest.mark.parametrize("settings", [
    {"PROJECT_ACCOUNTS": "intruder:admin:GC_INTRUDER_PASSWORD", "GC_INTRUDER_PASSWORD": LONG("intruder")},
    {"PROJECT_ZZZ": "1"},
    # also declared by project.sh: refused all the same, the environment neither replaces nor extends it
    {"PROJECT_ADMIN_ROLE": "admin"},
], ids=["intruder account with the admin role", "unknown variable", "project declaration"])
def test_a_project_declaration_in_the_environment_stops_the_start(app, settings):
    errors = refused_at_start(app, **settings)
    name = next(key for key in settings if key.startswith("PROJECT_"))
    assert f"{name} {SAID}" in errors, errors
