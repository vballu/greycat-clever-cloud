"""The launcher (scripts/run.sh) with the project.sh of a program other than the test program of conftest.py, and
every declaration of the launcher contract: its value when the project does not set it, a value that is set, and the
refusal of a wrong value.

Any GCL program starts with this launcher: each account's role, the admin account's role, the warm-up, the settings
prefixes and the place of the files/ folder are declared in scripts/project.sh.
"""
import json
import os

import pytest

from test_run import (ACCOUNTS_WAIT, HERE, LONG, app, bodies, calls, fake_curl, launches, refused_at_start,  # noqa: F401
                      start, stop, wait_for, wait_or_fail, with_token)
from test_run_proxy_and_settings import http_app, received

# A sensor program: two accounts on the `measure` role, one account with the role of its name, its own settings prefix,
# no warm-up, no check of the registrations made by `main`, no backups. The admin account keeps GreyCat's `admin` role:
# the program gives it no other.
PROGRAM = """PROJECT_PREFIXES="SENSORS_"
PROJECT_SETTINGS="SENSORS_UNIT"
PROJECT_ACCOUNTS="probe_north:measure:GC_PROBE_NORTH_PASSWORD probe_south:measure:GC_PROBE_SOUTH_PASSWORD reader:GC_READER_PASSWORD"
PROJECT_BACKUPS=0
"""
PASSWORDS = {"GC_PROBE_NORTH_PASSWORD": LONG("north"), "GC_PROBE_SOUTH_PASSWORD": LONG("south"),
             "GC_READER_PASSWORD": LONG("reader"), "GC_ADMIN_PASSWORD": LONG("admin")}


def program(app, text=PROGRAM, extra=""):
    (app / "scripts" / "project.sh").write_text(text + extra)


def test_any_program_starts_with_its_accounts_roles_and_prefix(app):
    """Two accounts on one role, the admin account with the `admin` role, a setting with the program's prefix, no
    warm-up. TRIPLESTORE_ is not a prefix of this program: the launcher does not control it."""
    program(app)
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), SENSORS_UNIT="celsius", TRIPLESTORE_QUERY_TEXT_MAX_KIB="512k", **PASSWORDS)
    try:
        wait_or_fail(lambda: len(bodies(app)) >= 4, first, ACCOUNTS_WAIT)
        made = calls(app)
        for account, role in (("probe_north", "measure"), ("probe_south", "measure"), ("reader", "reader"), ("admin", "admin")):
            assert f"call runtime::Identity::create {account} {role}" in made, made
        assert first.poll() is None
        serve = [line for line in launches(app) if line.startswith("serve")]
        assert len(serve) == 1 and "--backup_path" not in serve[0]
        assert not [line for line in made if "missing_registrations" in line]
    finally:
        stop(first)
    assert first.returncode == 0, first.stderr.read()
    assert sorted(json.loads(body) for body in bodies(app)) == sorted(
        [["probe_north", LONG("north")], ["probe_south", LONG("south")], ["reader", LONG("reader")], ["admin", LONG("admin")]])
    # files/ stays in the code folder (PROJECT_FILES_ON_STORE is 0 when not declared)
    assert not (app / "files").is_symlink()


@pytest.mark.parametrize("settings, said", [
    ({"SENSORS_UNKNOWN": "1"}, "SENSORS_UNKNOWN: unknown setting"),
    ({"SENSORS_UNIT": "cel\nsius"}, "SENSORS_UNIT: a control character"),
    ({"GC_WARM_UP": "1"}, "GC_WARM_UP: unknown setting"),
    ({"GC_WARM_UP_PASSWORD": LONG("e")}, "GC_WARM_UP_PASSWORD: unknown setting"),
    ({"GC_BACKUPS_MAX": "3"}, "GC_BACKUPS_MAX: unknown setting"),
], ids=["unknown prefix setting", "control character", "undeclared warm-up", "warm-up secret",
        "triple store setting"])
def test_the_settings_of_a_program_are_controlled_by_its_own_declarations(app, settings, said):
    program(app)
    assert said in refused_at_start(app, **settings)


@pytest.mark.parametrize("extra, said", [
    ('PROJECT_ACCOUNTS="probe:measure:x:GC_X"', "PROJECT_ACCOUNTS: 'probe:measure:x:GC_X'"),
    ('PROJECT_ACCOUNTS="Probe:GC_X"', "PROJECT_ACCOUNTS: 'Probe:GC_X'"),
    ('PROJECT_ACCOUNTS="probe:gc_x"', "PROJECT_ACCOUNTS: 'probe:gc_x'"),
    ('PROJECT_ACCOUNTS="probe"', "PROJECT_ACCOUNTS: 'probe'"),
    ('PROJECT_ACCOUNTS="probe:--url=x:GC_X"', "PROJECT_ACCOUNTS: 'probe:--url=x:GC_X'"),
    ('PROJECT_ACCOUNTS="probe:GC_A probe:GC_B"', "account probe is named twice"),
    ('PROJECT_ACCOUNTS="admin:GC_X"', "account admin is named twice, or is admin or root"),
    ('PROJECT_ACCOUNTS="root:admin:GC_X"', "account root"),
    ('PROJECT_ACCOUNTS="a1:GC_X b1:GC_X"', "GC_X is already used by another account"),
    ('PROJECT_ACCOUNTS="a1:GC_ADMIN_PASSWORD"', "GC_ADMIN_PASSWORD is already used"),
    # a password setting that is a setting of the launcher, reserved or declared by the project
    ('PROJECT_ACCOUNTS="warm_up:GC_WARM_UP_PASSWORD"', "account warm_up would take its password from GC_WARM_UP_PASSWORD"),
    ('PROJECT_ACCOUNTS="probe:GC_PORT"', "account probe would take its password from GC_PORT, a setting the launcher reserves"),
    ('PROJECT_ACCOUNTS="probe:SENSORS_UNIT"',
     "account probe would take its password from SENSORS_UNIT, a setting the launcher reserves or the project declares"),
    ('PROJECT_ACCOUNTS="probe:GREYCAT_PASSWORD"', "under a prefix the launcher reserves (GREYCAT_, PROJECT_)"),
    ('PROJECT_ADMIN_ROLE="--zz"', "PROJECT_ADMIN_ROLE must be a role name"),
    ('PROJECT_ADMIN_ROLE=""', "PROJECT_ADMIN_ROLE must be a role name"),
    ('PROJECT_ADMIN_ROLE="Admin"', "PROJECT_ADMIN_ROLE must be a role name"),
    ('PROJECT_PREFIXES="sensors_"', "PROJECT_PREFIXES: 'sensors_' is not a settings prefix"),
    ('PROJECT_PREFIXES="SENSORS"', "PROJECT_PREFIXES: 'SENSORS' is not a settings prefix"),
    ('PROJECT_PREFIXES="GREYCAT_"', "PROJECT_PREFIXES: GREYCAT_ is already controlled"),
    ('PROJECT_PREFIXES="GC_"', "PROJECT_PREFIXES: GC_ is already controlled"),
    ('PROJECT_PREFIXES="SENSORS_ SENSORS_"', "SENSORS_ is already controlled by the launcher, or named twice"),
    ('PROJECT_CEILINGS="sensors_max"', "PROJECT_CEILINGS: 'sensors_max'"),
    ('PROJECT_SETTINGS="SENSORS-UNIT"', "PROJECT_SETTINGS: 'SENSORS-UNIT'"),
    ('PROJECT_SECRETS="GC_X gc_y"', "PROJECT_SECRETS: 'gc_y'"),
    ('PROJECT_RANGES="SENSORS_N:1"', "PROJECT_RANGES: 'SENSORS_N:1'"),
    ('PROJECT_START_CHECK="--url=http://elsewhere"', "PROJECT_START_CHECK must be a GreyCat function"),
    ('PROJECT_BACKUPS=2', "PROJECT_BACKUPS must be 0 or 1"),
    ('PROJECT_FILES_ON_STORE=yes', "PROJECT_FILES_ON_STORE must be 0 or 1"),
    ('PROJECT_ADMIN_ROL="admin"', "PROJECT_ADMIN_ROL is not a launcher declaration"),
    ('PROJECT_WARM_UP_FUNCTION="--url=x"', "PROJECT_WARM_UP_FUNCTION must be a GreyCat function"),
    ('PROJECT_WARM_UP_FUNCTION="sensors::read"', "PROJECT_WARM_UP_ACCOUNT must be the name of the warm-up account"),
    ('PROJECT_WARM_UP_FUNCTION="sensors::read"\nPROJECT_WARM_UP_ACCOUNT="probe_north"\nPROJECT_WARM_UP_PASSWORD="GC_UNKNOWN_PASSWORD"',
     "PROJECT_WARM_UP_PASSWORD must be the password setting"),
    ('PROJECT_WARM_UP_FUNCTION="sensors::read"\nPROJECT_WARM_UP_ACCOUNT="probe_north"\nPROJECT_WARM_UP_ARGUMENTS="true;id"',
     "PROJECT_WARM_UP_ARGUMENTS: JSON values"),
    ('PROJECT_WARM_UP_FUNCTION="sensors::read"\nPROJECT_WARM_UP_ACCOUNT="probe_north"\nPROJECT_WARM_UP_FILE="../list.txt"',
     "PROJECT_WARM_UP_FILE must be a path inside the server folder"),
    ('PROJECT_WARM_UP_ACCOUNT="probe_north"', "PROJECT_WARM_UP_ACCOUNT is set without PROJECT_WARM_UP_FUNCTION"),
], ids=["account with four fields", "account in capitals", "setting in lower case", "account without setting",
        "role as an option", "duplicate account", "admin account", "root account", "shared password",
        "operator password", "warm-up password for an account", "launcher setting for a password",
        "declared setting for a password", "GREYCAT_ setting for a password", "admin role as an option", "empty admin role", "admin role in capitals",
        "prefix in lower case", "prefix without underscore", "GREYCAT_ prefix", "GC_ prefix", "duplicate prefix",
        "badly named ceiling", "badly named setting", "badly named secret", "incomplete range", "check as an option",
        "backups", "files folder", "unknown declaration", "warm-up as an option", "warm-up without account",
        "warm-up without a known password", "warm-up arguments", "list outside the folder",
        "half-declared warm-up"])
def test_a_wrong_declaration_stops_the_start_before_anything(app, extra, said):
    """A wrong declaration in project.sh stops the start before the announcement, the lock and GreyCat, with its
    name."""
    program(app, extra="\n" + extra + "\n")
    errors = refused_at_start(app, **PASSWORDS)
    assert said in errors and "scripts/project.sh" in errors, errors


def test_a_program_without_backups_declared_stops(app):
    program(app, text=PROGRAM.replace("PROJECT_BACKUPS=0\n", ""))
    assert "PROJECT_BACKUPS must be 0 or 1" in refused_at_start(app)


def test_the_admin_role_of_the_program_and_its_setting(app):
    """PROJECT_ADMIN_ROLE gives the admin account's role; GC_ADMIN_ROLE takes precedence over it."""
    program(app, extra='PROJECT_ADMIN_ROLE="guardian"\n')
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_ADMIN_PASSWORD=LONG("admin"))
    try:
        wait_or_fail(lambda: "call runtime::Identity::create admin guardian" in calls(app), first, ACCOUNTS_WAIT)
    finally:
        stop(first)
    second = start(app, "b", PATH=fake_curl(app), GC_ADMIN_PASSWORD=LONG("admin"), GC_ADMIN_ROLE="admin")
    try:
        wait_or_fail(lambda: "call runtime::Identity::create admin admin" in calls(app), second, ACCOUNTS_WAIT)
    finally:
        stop(second)


@pytest.mark.parametrize("value, good", [("0", True), ("250", True), ("12k", False), ("012", False)])
def test_the_ceilings_of_a_program_are_whole_numbers(app, value, good):
    program(app, extra='PROJECT_CEILINGS="SENSORS_MAX"\n')
    if not good:
        assert "SENSORS_MAX must be a whole number" in refused_at_start(app, SENSORS_MAX=value)
        return
    first = start(app, "a", SENSORS_MAX=value)
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
    finally:
        stop(first)


@pytest.mark.parametrize("declared, value, good", [
    (True, "1", True), (True, "100", True), (True, "0", False), (True, "101", False), (True, "05", False),
    (False, "50", False)])
def test_a_setting_declared_only_by_its_range_is_known_and_checked(app, declared, value, good):
    """A setting declared only in PROJECT_RANGES is a known setting: within its range it is accepted, outside it stops
    the start. Without a declaration, a setting with the program's prefix stays unknown."""
    program(app, extra='PROJECT_RANGES="SENSORS_THRESHOLD:1:100"\n' if declared else "")
    if not good:
        said = "SENSORS_THRESHOLD must be a whole number from 1 to 100" if declared else "SENSORS_THRESHOLD: unknown setting"
        assert said in refused_at_start(app, SENSORS_THRESHOLD=value)
        return
    first = start(app, "a", SENSORS_THRESHOLD=value)
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app))), first.poll()
    finally:
        stop(first)


def test_the_warm_up_of_a_program_calls_its_function_with_its_account(app):
    """The warm-up declared by the program: its function, its fixed arguments after each line, its account and the
    setting that holds its password, which stays outside every environment."""
    http_app(app)
    program(app, extra='PROJECT_WARM_UP_FUNCTION="sensors::read"\nPROJECT_WARM_UP_ACCOUNT="probe_north"\n'
                       'PROJECT_WARM_UP_PASSWORD="GC_PROBE_NORTH_PASSWORD"\nPROJECT_WARM_UP_ARGUMENTS=\'"day",3\'\n')
    first = start(app, "a", GC_WARM_UP="1", GC_WARM_UP_FILE="warm_up_queries.txt", **PASSWORDS)
    try:
        wait_or_fail(lambda: any(path == "/sensors::read" for _, path, _, _ in received(app)), first)
    finally:
        stop(first)
    calls_made = received(app)
    logins = [json.loads(body) for _, path, _, body in calls_made if path == "/runtime::Identity::login"]
    assert logins == [["probe_north", LONG("north")]]
    warmed = [(auth, json.loads(body)) for _, path, auth, body in calls_made if path == "/sensors::read"]
    assert warmed == [("session", ["ASK { ?s ?p ?o }", "day", 3])]


def test_the_files_folder_of_greycat_goes_next_to_the_storage_when_the_program_asks(app):
    """PROJECT_FILES_ON_STORE=1: GreyCat's files/ folder is a link to files/ next to the storage, set after the lock is
    acquired; a new launch on the same storage keeps it."""
    program(app, extra="PROJECT_FILES_ON_STORE=1\n")
    for instance in ("a", "b"):
        first = start(app, instance)
        try:
            assert wait_for(lambda: len([line for line in launches(app) if line.startswith("serve")]) >= (1 if instance == "a" else 2))
            # the launcher resolves GC_STORE_DIR to its real folder, and the files folder follows from it
            assert os.readlink(app / "files") == f"{(app / 'storage' / 'v0').resolve()}/files"
            assert (app / "storage" / "v0" / "files").is_dir()
        finally:
            stop(first)


def test_a_files_folder_already_in_the_code_folder_stops_a_program_that_puts_it_on_the_storage(app):
    """An ordinary files/ in the code folder (a launch without PROJECT_FILES_ON_STORE, tests) is neither moved nor
    deleted: the start stops, and the log gives the reason."""
    program(app, extra="PROJECT_FILES_ON_STORE=1\n")
    (app / "files" / "automate").mkdir(parents=True)
    errors = refused_at_start(app)
    assert "files already exists in the code folder" in errors, errors
    assert (app / "files" / "automate").is_dir() and not (app / "files").is_symlink()


def test_a_files_link_left_by_a_program_on_the_storage_stops_a_program_that_keeps_it_local(app):
    """The triple store keeps files/ in the code folder (PROJECT_FILES_ON_STORE=0): a `files` link left by a launch
    linked to the storage stops the start, so GreyCat does not write next to a storage it may not hold."""
    (app / "elsewhere").mkdir()
    os.symlink("elsewhere", app / "files")
    errors = refused_at_start(app)
    assert "files is a link" in errors, errors
    assert os.readlink(app / "files") == "elsewhere"


def test_a_project_variable_of_the_environment_is_not_a_declaration(app):
    """A PROJECT_ variable from the environment (a platform, a continuous integration) is never read as a project
    declaration. Nor is it skipped silently: it stops the start, naming the variable, before anything is launched
    (see test_project_environment.py). Only the declarations that project.sh sets without
    exporting them are read."""
    first = start(app, "a", PROJECT_ID="a-platform-project")
    try:
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert first.returncode == 1 and "PROJECT_ID is in the environment" in errors, errors
    assert launches(app) == []
