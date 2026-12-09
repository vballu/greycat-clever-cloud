"""The permissions of the exposed functions and the project's roles, read from the GCL code.

An `@expose` function without `@permission` is open to `api`. A role holding `api` can call every exposed function
that has no permission of its own (diagnostic::wait, which saturates GreyCat; load_api::drop_graph, which deletes a
held graph; runtime::Identity::set_password on itself). Every exposed function carries a written permission, and the
bridge's accounts do not hold `api`.
With `api`, the `automate` role would have `runtime::Identity::token` on itself (a ten-year session that survives a
password change and a restart) and `set_password` (a one-character password). No project function is open to `api`,
and only the Explorer's role keeps it.
Called role by role through a running GreyCat, the same rules are checked by `tools/test_integration_roles.py`.
"""
import re
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent

# The bridge's write functions (`bridge/src/greycat.rs`, account GREYCAT_WRITE_USER): the `write`
# permission opens only these. Each one counts the bytes written against the client's quota.
WRITING = {"sparql_api::update_counted", "sparql_api::update_within_counted", "load_api::apply_within"}
# The writes that nothing counts: for the loader, never for the bridge's accounts (otherwise the bridge's write account
# would write to GreyCat with no quota).
UNCOUNTED = {"sparql_api::update", "sparql_api::update_within", "load_api::apply"}


def exposed():
    """Every exposed function of the project: {module::name: written permission, or None}."""
    found = {}
    for path in sorted((SERVER / "src").rglob("*.gcl")):
        if path.name.endswith("_test.gcl"):
            continue
        lines = path.read_text().splitlines()
        for at, line in enumerate(lines):
            if line.strip() != "@expose":
                continue
            permission = None
            for following in lines[at + 1:]:
                said = re.match(r'\s*@permission\("([^"]+)"\)', following)
                if said:
                    permission = said.group(1)
                name = re.match(r"\s*(?:static )?fn (\w+)", following)
                if name:
                    found[f"{path.stem}::{name.group(1)}"] = permission
                    break
    return found


def roles():
    text = (SERVER / "project.gcl").read_text()
    return {name: set(re.findall(r'"([^"]+)"', rest)) for name, rest in re.findall(r'@role\("([^"]+)",([^)]*)\)', text)}


def test_every_exposed_function_names_its_permission():
    functions = exposed()
    # reading the code does find the functions (an empty read would let everything through)
    assert len(functions) > 50 and "sparql_api::query_as" in functions and "bulk_api::bulk_held_slice" in functions
    missing = sorted(name for name, permission in functions.items() if permission is None)
    assert missing == [], f"exposed functions without @permission, hence open to api: {missing}"
    # none is open to `api`, not even deliberately
    assert sorted(name for name, permission in functions.items() if permission == "api") == []
    assert functions["diagnostic::compact"] == "maintenance"
    # the storage size, read by the bridge with its read account (safety net against disk exhaustion)
    assert functions["diagnostic::storage_bytes"] == "read"
    assert functions["revocation_api::take_back"] == functions["revocation_api::give_back"] == "revoke"
    assert functions["load_api::task_states"] == "load"
    # the object sets a query reads instead of the triples: read, like the triples they come from (load_api::stats,
    # load_api::has_incoming), and like them closed to a bridge task (`BridgeTasks::refuse`)
    assert functions["load_api::objects_of"] == functions["load_api::stats"] == functions["load_api::has_incoming"] == "read"


def test_writing_is_only_the_counted_functions_of_the_bridge():
    functions = exposed()
    assert {name for name, permission in functions.items() if permission == "write"} == WRITING
    # creating, clearing, deleting and renaming a graph, and all loading, belong to the loader
    for name in ("load_api::create_graph", "load_api::drop_graph", "load_api::rename_graph", "load_api::clear_graph",
                 "load_api::ingest", "load_api::import_file", "load_api::remove_triples", "bulk_api::bulk_fold"):
        assert functions[name] == "load", name
    # `wait` belongs to compaction and the loaders, not to `debug`, which the viewer role holds; so does `reads`, which
    # runs a query, its reads counted at 1 per cent, to measure them, and also asks for `read` (test_integration_roles.py)
    assert functions["diagnostic::wait"] == functions["diagnostic::reads"] == "maintenance"


# The bulk load functions a loader calls. A pass, a proof or a step that empties or completes an index is exposed only
# signed by the launch that holds the graph (`bulk_held_*`): exposed unsigned, it would let a loader that lost its hold
# write into the graph.
BULK = {
    "bulk_api::bulk_hold", "bulk_api::bulk_beat", "bulk_api::bulk_release", "bulk_api::bulk_open", "bulk_api::bulk_progress",
    "bulk_api::bulk_held_slice", "bulk_api::bulk_held_step", "bulk_api::bulk_held_expect", "bulk_api::bulk_held_adopt",
    "bulk_api::bulk_fold", "bulk_api::bulk_forms",
}


def test_the_bulk_load_exposes_only_its_signed_calls_and_its_hold():
    functions = exposed()
    assert {name for name in functions if name.startswith("bulk_api::")} == BULK
    assert {functions[name] for name in BULK} == {"load"}


def test_the_uncounted_updates_are_closed_to_the_accounts_of_the_bridge():
    functions = exposed()
    held = roles()
    for name in UNCOUNTED:
        assert functions[name] == "load", name
        assert functions[name] not in held["writer"] | held["reader"], name
    # the loader and the administrator keep them
    assert "load" in held["automate"] and "load" in held["full_admin"]


def test_no_function_of_the_project_is_open_to_debug():
    """The `viewer` role (the admin account's default) keeps `debug` for the Explorer. `diagnostic::wait` under
    `debug` would let it occupy every GreyCat thread. No project function is open to `debug`: what the viewer role
    calls in the project is limited to reading."""
    functions = exposed()
    assert sorted(name for name, permission in functions.items() if permission == "debug") == []
    held = roles()["viewer"]
    assert {permission for permission in functions.values() if permission in held} == {"read"}


def test_the_accounts_of_the_bridge_hold_neither_api_nor_loading():
    held = roles()
    assert held["reader"] == {"public", "read"}
    assert held["writer"] == {"public", "read", "write"}
    # the loader reads, writes, loads, reads the storage size and compacts, without revoking a token or holding `api`
    assert held["automate"] == {"public", "debug", "maintenance", "read", "write", "load"}
    # the default human administrator reads and sees the Explorer, without writing or loading
    assert held["viewer"] == {"public", "api", "debug", "read"}
    assert {"revoke", "write", "load", "maintenance", "admin"} <= held["full_admin"]
    assert [name for name, permissions in held.items() if "revoke" in permissions] == ["full_admin"]
    # only the Explorer (viewer) and administration hold `api`; GreyCat's admin role, declared again, keeps the
    # permissions from lib/std/runtime.gcl and receives `maintenance` (bin/greycat call diagnostic::compact)
    assert sorted(name for name, permissions in held.items() if "api" in permissions) == ["admin", "full_admin", "viewer"]
    assert held["admin"] == {"public", "admin", "api", "debug", "world", "maintenance"}
    standard = (SERVER / "lib" / "std" / "runtime.gcl").read_text()
    assert '@role("admin", "public", "admin", "api", "debug", "world");' in standard, "GreyCat's admin role has changed: copy its permissions into project.gcl"
