"""A real backup and a real restore through `run.sh`, with the GreyCat the suite installs.

`greycat restore` started without the archive is taken by GreyCat 8.4.666 for "No file to restore" (code 0, nothing
written), and the tests of the launcher cannot see it: their fake GreyCat does not read its argument. This module runs
the whole path on the real one: a graph loaded, a full
backup (`runtime::Runtime::backup_full`), a write after it, the storage moved aside, `GC_MAINTENANCE=restore`, then a
normal start that serves the graph as it was at the backup. A truncated archive is never put in place, and no start
serves while its new folder is there.

A restore replaces the key that signs GreyCat's sessions: a bridge started before it has its session refused once
(401), logs in again, and its client receives the response.
"""
import http.client
import os
import socket
import subprocess
import time
import types
from pathlib import Path

import pytest

import bridge_binary
from test_integration_loading import (BRIDGE_PASSWORDS, EXPECTED, bridge_accounts_ready, end_server,  # noqa: F401
                                      free_port, fresh, launch, launch_owned, load, own_home, running_greycat,
                                      server_settings, sorted_files, start_bridge, stop_bridge, triples_of, volume)

BRIDGE = Path(__file__).resolve().parent.parent / "bridge" / "target" / "release" / "oxigraph-bridge"

# One run of run.sh that does not serve (a restore, or a start that refuses): it exits on its own, within this bound.
RUN_MAX = 180
# the greycat command calls GreyCat on this machine: no proxy (see run.sh, WITHOUT_PROXY)
NO_PROXY = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")


def run_once(folder, home, extra):
    """Runs run.sh on the storage of `folder` until it exits, its output in `folder/run.log`. Returns its code and
    its output."""
    log = Path(folder) / "run.log"
    with open(log, "ab") as out:
        done = subprocess.run(["bash", str(home / "scripts" / "run.sh")], env=server_settings(folder, free_port(), extra),
                              cwd=home, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, timeout=RUN_MAX)
    return done.returncode, log.read_text(errors="replace")


def backup(client):
    """A full backup of the running test GreyCat, through the greycat command and the storage's root token, as an
    operator runs it on the instance. Returns the archive."""
    home = client.home
    env = {name: value for name, value in os.environ.items() if name not in NO_PROXY and not name.startswith("GREYCAT_")}
    done = subprocess.run([str(home / "bin" / "greycat"), "call", f"--url={client.url}", "runtime::Runtime::backup_full"],
                          cwd=home, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    archives = sorted((home / "gcdata").resolve().parent.joinpath("backups").glob("*.gcbkp"))
    assert len(archives) == 1, archives
    return archives[0]


@pytest.mark.timeout(600)  # three starts of GreyCat, a backup and two restores, on a loaded CI runner
def test_a_real_backup_is_restored_by_run_sh_then_served(tmp_path_factory, sorted_files, tmp_path):
    folder = tmp_path_factory.mktemp("restored")
    first = running_greycat(tmp_path_factory, store=folder)
    client = next(first)
    try:
        load(client, "kept", sorted_files, tmp_path)
        assert triples_of(client, "kept") == EXPECTED
        archive = backup(client)
        # a write after the backup, which the restore takes back: the graph is dropped
        fresh(client, "kept")
    finally:
        first.close()
    home = folder / "server"
    store = volume(folder) / "gcdata"
    assert (volume(folder) / "initialised").exists()
    # the archive is kept outside the volume's folders that the restore reads, as an operator copies it
    kept = tmp_path / "backup.gcbkp"
    kept.write_bytes(archive.read_bytes())
    store.rename(volume(folder) / "gcdata.before-restore")

    # an empty storage on a volume that has served: a normal start refuses it
    code, said = run_once(folder, home, {})
    assert code == 1 and "has been served from this volume" in said, said

    code, said = run_once(folder, home, {"GC_MAINTENANCE": "restore", "GC_RESTORE_URL": kept.as_uri()})
    assert code == 0, said
    assert "restore: finished" in said and "GreyCat is ready" not in said, said
    assert not (volume(folder) / "gcdata.restoring").exists()
    assert (store / "index.bin").exists()

    second = running_greycat(tmp_path_factory, store=folder)
    client = next(second)
    try:
        assert triples_of(client, "kept") == EXPECTED
    finally:
        second.close()

    # A truncated archive (half of it), into a new volume: `greycat restore` fails, nothing is put in place, and no
    # start serves while the new folder is there, although that volume has never served.
    half = tmp_path / "half.gcbkp"
    data = kept.read_bytes()
    half.write_bytes(data[: len(data) // 2])
    other = tmp_path_factory.mktemp("truncated")
    other_home = own_home(other)
    code, said = run_once(other, other_home, {"GC_MAINTENANCE": "restore", "GC_RESTORE_URL": half.as_uri()})
    # on GreyCat 8.4.666, a truncated archive makes `greycat restore` itself fail, once part of the storage is written
    assert code == 1 and "restore failed: greycat restore failed" in said and "Nothing has been put in place" in said, said
    assert not (volume(other) / "gcdata").exists() or list((volume(other) / "gcdata").iterdir()) == []
    assert (volume(other) / "gcdata.restoring" / "gcdata").is_dir() and not (volume(other) / "initialised").exists()
    code, said = run_once(other, other_home, {})
    assert code == 1 and "was left by a restore that did not finish" in said, said
    (other_home / "gcdata").unlink(missing_ok=True)


def bridge_sent(port, body, kind, accept=None):
    """One SPARQL call to the bridge, as a client behind the platform's proxy. Returns its status and its text."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    headers = {"Content-Type": kind, "X-Forwarded-For": "10.7.1.1", **({"Accept": accept} if accept else {})}
    try:
        connection.request("POST", "/sparql", body=body.encode(), headers=headers)
        answer = connection.getresponse()
        return answer.status, answer.read().decode(errors="replace")
    finally:
        connection.close()


@pytest.mark.timeout(600)  # two starts of GreyCat, a backup and a restore, on a loaded CI runner
def test_a_bridge_started_before_a_restore_logs_in_again_and_serves(tmp_path_factory, tmp_path):
    """On GreyCat 8.4.666, the restored database has another `security/private_key` and another root
    password. A session opened before the restore is refused (401) on any call that needs one (the public
    `runtime::Identity::permissions` answers 200 to a refused session, as to anyone, and would hide it). The bridge
    logs the refusal once, logs in again, replays the read, and its client receives 200 with the data of the backup."""
    bridge_binary.ready(BRIDGE)
    folder = tmp_path_factory.mktemp("bridge-restore")
    home = own_home(folder)
    log = folder / "server.log"

    def start(port):
        return launch(["bash", str(home / "scripts" / "run.sh")], server_settings(folder, port), home, log,
                      f"restore with a bridge, storage {folder}")

    def serving(port=None):
        server, port = launch_owned(start, lambda stopped: end_server(stopped, home), port=port)
        bridge_accounts_ready(port, None, time.time() + 90, log)
        return server, port

    graph = "<urn:restore:graph>"
    read = f"SELECT ?o WHERE {{ GRAPH {graph} {{ ?s ?p ?o }} }}"
    journal_path = tmp_path / "bridge.log"
    server, port = serving()
    bridge = held = None
    # kept open while the bridge runs: its output is copied there until it stops
    journal = journal_path.open("ab")
    try:
        environment = {
            "PATH": os.environ["PATH"], "GREYCAT_URL": f"http://127.0.0.1:{port}",
            "GREYCAT_USER": "reader", "GREYCAT_PASSWORD": BRIDGE_PASSWORDS["reader"],
            "GREYCAT_WRITE_USER": "writer", "GREYCAT_WRITE_PASSWORD": BRIDGE_PASSWORDS["writer"],
            "BRIDGE_PUBLIC_URL": "http://bridge.test/sparql", "BRIDGE_TRUSTED_PROXIES": "1",
            "BRIDGE_TRUSTED_PROXY_ADDRESSES": "127.0.0.1", "BRIDGE_TEST_LOCAL_TRUSTED_PROXIES": "1",
            "BRIDGE_CLIENT_CONCURRENCY_LIMIT": "0",
        }
        bridge, bridge_port = start_bridge([str(BRIDGE)], environment, journal=journal)
        assert bridge_port, f"the bridge stopped before listening (log: {journal_path})"
        insert = f'INSERT DATA {{ GRAPH {graph} {{ <urn:r:s> <urn:r:p> "%s" }} }}'
        status, said = bridge_sent(bridge_port, insert % "before", "application/sparql-update")
        assert status in (200, 204), (status, said[:300])
        # the bridge's read session, opened before the backup
        status, said = bridge_sent(bridge_port, read, "application/sparql-query", "application/sparql-results+json")
        assert status == 200 and '"before"' in said, (status, said[:300])
        archive = backup(types.SimpleNamespace(home=home, url=f"http://127.0.0.1:{port}"))
        kept = tmp_path / "backup.gcbkp"
        kept.write_bytes(archive.read_bytes())
        # a write after the backup, which the restore takes back
        status, said = bridge_sent(bridge_port, insert % "after", "application/sparql-update")
        assert status in (200, 204), (status, said[:300])
        end_server(server, home)
        server = None
        # the port stays reserved by the test until just before GreyCat starts again: bound, not listening, so that
        # the system hands it to no other test, and the bridge's calls are refused as by a stopped GreyCat
        held = socket.socket()
        held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        held.bind(("127.0.0.1", port))
        (volume(folder) / "gcdata").rename(volume(folder) / "gcdata.before-restore")
        code, said = run_once(folder, home, {"GC_MAINTENANCE": "restore", "GC_RESTORE_URL": kept.as_uri()})
        assert code == 0 and "restore: finished" in said, said
        # the same port: the bridge's GREYCAT_URL does not change
        held.close()
        server, _ = serving(port)
        status, said = bridge_sent(bridge_port, read, "application/sparql-query", "application/sparql-results+json")
        assert status == 200 and '"before"' in said and '"after"' not in said, (status, said[:300])
        # the bridge writes its log through a queue: the line may follow the response by a few milliseconds
        refused = "GreyCat refuses the session of the account reader (401): new login,"
        deadline = time.time() + 5
        while refused not in journal_path.read_text(errors="replace") and time.time() < deadline:
            time.sleep(0.05)
        logged = journal_path.read_text(errors="replace")
        assert refused in logged, logged[-2000:]
        assert BRIDGE_PASSWORDS["reader"] not in logged and BRIDGE_PASSWORDS["writer"] not in logged
    finally:
        # each stop is reached even if the one before it fails: no GreyCat and no port left behind
        try:
            if bridge:
                stop_bridge(bridge)
        finally:
            journal.close()
            if held:
                held.close()
            if server:
                end_server(server, home)
