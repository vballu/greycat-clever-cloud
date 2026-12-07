"""The start script and the lock: secrets, passwords, folder and storage, exit codes.
With the fake programs of the other suites. No process in the tree carries the passwords. A password is measured in
characters and must be varied. A code folder serves only one storage. The signed restore link appears on no command
line. run.sh exits with a failure when GreyCat stops on its own. An empty lease is never taken over.
"""
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from conftest import lease, put_lease, released, taken_by_another
from test_run import (ACCOUNTS_WAIT, CHANGES, FAKE, HERE, LISTEN, LONG, app, bodies, fake_curl, launches, start, stop,  # noqa: F401
                      wait_for, wait_or_fail, with_token)


def environment(pid):
    """A process's initial environment, as `ps eww` or /proc/PID/environ show it. Empty if the system does not give it
    (a system program on macOS)."""
    proc = f"/proc/{pid}/environ"
    if os.path.exists(proc):
        try:
            with open(proc, "rb") as handle:
                return handle.read().replace(b"\0", b"\n").decode(errors="replace")
        except OSError:
            return ""
    done = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return done.stdout


def group(pid):
    """The processes in the group of `pid` (run.sh started in its own session): run.sh, the keeper, GreyCat, the
    watcher, the warm-up."""
    done = subprocess.run(["ps", "-axww", "-o", "pid=,pgid=,command="], capture_output=True, text=True)
    members = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[1] == str(pid):
            members.append((int(parts[0]), parts[2] if len(parts) > 2 else ""))
    return members


# --- no process in the tree carries the passwords ----------------------------------------------------------------------

SLOW_CURL = """#!/usr/bin/env bash
# fake curl: sets the passwords (-K); the warm-up login returns a session; its queries take a while
dir="$(dirname "$0")/.."
case " $* " in
  *" -K "*"sparql_api::query"*) cat /dev/fd/3 > /dev/null; cat > /dev/null; sleep 30; printf '200 0.1' ;;
  *" -K "*) cat /dev/fd/3 > /dev/null; { cat; echo "--end--"; } >> "$dir/curl_bodies.txt" ;;
  *"runtime::Identity::login"*) cat > /dev/null; printf '"session"' ;;
  *" -o /dev/null http://127.0.0.1:"*"/ ") exit 0 ;;  # the start wait: GreyCat answers
  *) exit 7 ;;
esac
exit 0
"""


def test_no_process_of_the_tree_carries_a_password(app):
    """`unset` removes the passwords only for the programs started afterwards: the initial environment of run.sh, and
    of each of its subshells (the watcher, which lives as long as GreyCat; the warm-up), would show them for GreyCat's
    whole life (`ps eww`). run.sh therefore restarts itself without them. The test reads the environment of every
    process in the group while GreyCat runs and the warm-up runs a slow query."""
    secrets = {"GC_ADMIN_PASSWORD": LONG("tree-admin"), "GC_AUTOMATE_PASSWORD": LONG("tree-automate"),
               "GC_READER_PASSWORD": LONG("tree-reader"), "GC_WRITER_PASSWORD": LONG("tree-writer"),
               "GC_WARM_UP_PASSWORD": LONG("tree-warm-up")}
    with_token(app)
    shutil_copy(HERE / "warmup.sh", app / "scripts" / "warmup.sh")
    (app / "queries.txt").write_text("ASK { ?s ?p ?o }\n")
    folder = app / "fake"
    folder.mkdir()
    (folder / "curl").write_text(SLOW_CURL)
    (folder / "curl").chmod(0o755)
    first = start(app, "a", PATH=f"{folder}:{os.environ['PATH']}", GC_WARM_UP="1", GC_WARM_UP_FILE="queries.txt",
                  **secrets)
    try:
        wait_or_fail(lambda: len(bodies(app)) >= 4, first, ACCOUNTS_WAIT)
        # the warm-up runs its slow query: its subshell and its curl are in the group. The query starts right after
        # the accounts, and the two waits together stay under the test's time limit.
        if not wait_for(lambda: any("sparql_api::query" in command for _, command in group(first.pid)), 8):
            # the failure says what the test saw: run.sh's group, then the end of its error output
            members = group(first.pid)
            stop(first)
            pytest.fail(f"the warm-up's slow query is not seen in the group: {members}\n"
                        f"run.sh, error output: {first.stderr.read()[-3000:]}", pytrace=False)
        members = group(first.pid)
        seen = {pid: environment(pid) for pid, _ in members}
    finally:
        stop(first)
    # the reading does see the environment: that of run.sh and its subshells carries GC_PORT
    readable = [pid for pid, text in seen.items() if "GC_PORT=" in text]
    assert first.pid in readable, seen.get(first.pid)
    assert len(readable) >= 3, members
    for pid, text in seen.items():
        for name, value in secrets.items():
            assert value not in text, f"{name} in the environment of process {pid}: {dict(members)[pid]}"
        assert "_PASSWORD=" not in text, dict(members)[pid]
    # the accounts are still set up, each with its password
    assert sorted(json.loads(body) for body in bodies(app)) == sorted(
        [["admin", secrets["GC_ADMIN_PASSWORD"]], ["automate", secrets["GC_AUTOMATE_PASSWORD"]],
         ["reader", secrets["GC_READER_PASSWORD"]], ["writer", secrets["GC_WRITER_PASSWORD"]]])


def test_the_group_reads_whole_command_lines_whatever_the_width_asked(monkeypatch):
    """`ps` without `-ww` cuts each line at the width of COLUMNS (procps), or of the terminal. On the platform, at the
    quick test tier, the suite can run with COLUMNS=80: the line of the warm-up's curl would be cut before
    "sparql_api::query", and the password test would never see it in the group. The reading takes whole lines, whatever
    the width asked."""
    monkeypatch.setenv("COLUMNS", "40")
    word = "mark-" + "x" * 150 + "-sparql_api::query"
    process = subprocess.Popen(["bash", "-c", "sleep 30; : " + word], start_new_session=True)
    try:
        assert wait_for(lambda: any(word in command for _, command in group(process.pid)), 10), group(process.pid)
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)


def shutil_copy(source, target):
    import shutil
    shutil.copy(source, target)


def test_the_script_takes_no_argument(app):
    """The restart passes an argument to the script: a manual launch with an argument is refused, before anything."""
    first = subprocess.run(["bash", str(app / "scripts" / "run.sh"), "--secrets-on-descriptor-4"],
                           env={"PATH": os.environ["PATH"], "GC_STORE_DIR": "storage/v0", "GC_ADMIN_PASSWORD": LONG("argument")},
                           cwd=app, capture_output=True, text=True, timeout=30)
    assert first.returncode == 1 and "start run.sh without arguments" in first.stderr
    assert launches(app) == []
    other = subprocess.run(["bash", str(app / "scripts" / "run.sh"), "other"], env={"PATH": os.environ["PATH"]}, cwd=app,
                           capture_output=True, text=True, timeout=30)
    assert other.returncode == 1 and "takes no arguments" in other.stderr


# --- length in characters, whatever the locale; enough different characters ---------------------------------------------

@pytest.mark.parametrize("value, said", [("€" * 11, "shorter than 32 characters"), ("a" * 40, "fewer than 8 different characters"),
                                         ("ab" * 20, "fewer than 8 different characters")],
                         ids=["eleven euros under the C locale", "a single character", "two characters"])
def test_a_password_is_measured_in_characters_and_variety(app, value, said):
    """Under the C locale, `${#value}` counts bytes: eleven "€" (33 bytes) would pass the 32 rule, and so would 40
    times "a" without the variety rule. Both stop the start, before the lock, with the setting's name and without
    the value."""
    first = start(app, "a", LC_ALL="C", GC_READER_PASSWORD=value)
    try:
        assert first.wait(timeout=20) == 1
    finally:
        stop(first)
    errors = first.stderr.read()
    assert "GC_READER_PASSWORD" in errors and said in errors and value[:4] not in errors
    assert launches(app) == []
    assert lease(app / "storage" / "v0" / "instance.lock") is None


def test_a_long_varied_password_with_accents_is_taken_under_the_c_locale(app):
    with_token(app)
    value = "password-with-accents-éèàçù€-0123456789"
    first = start(app, "a", PATH=fake_curl(app), LC_ALL="C", GC_READER_PASSWORD=value)
    try:
        assert wait_for(lambda: ["reader", value] in [json.loads(body) for body in bodies(app)])
    finally:
        stop(first)


# --- one code folder, one storage ---------------------------------------------------------------------------------------

def test_a_second_launch_in_the_same_folder_on_another_storage_is_refused(app):
    """A test GreyCat runs in the folder, on storage A. A second launch in the same folder, on storage B, that rewrote
    the gcdata link before its checks would make the first GreyCat write into B. It is refused, and the link still
    points to A."""
    first = start(app, "a", GC_STORE_DIR="storageA/v0")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        assert os.readlink(app / "gcdata") == str((app / "storageA" / "v0" / "gcdata").resolve())
        second = start(app, "b", GC_STORE_DIR="storageB/v0")
        assert second.wait(timeout=30) == 1
        errors = second.stderr.read()
        assert "another launch" in errors and "storageA" in errors and "start-up stopped" in errors
        assert os.readlink(app / "gcdata") == str((app / "storageA" / "v0" / "gcdata").resolve())
        assert lease(app / "storageB" / "v0" / "instance.lock") is None
        assert len([line for line in launches(app) if line.startswith("serve")]) == 1
        assert first.poll() is None
    finally:
        stop(first)
    # the clean stop removes the announcement: a launch on B then gets through
    assert not list(app.glob("gcdata.launcher.*"))


def test_the_link_moves_only_after_the_lock_of_the_storage_is_taken(app):
    """A launch that cannot acquire the lock of its storage (another instance holds it, from another folder) does not
    touch the link left by the previous launch."""
    os.symlink("old/v0/gcdata", app / "gcdata")
    lock = app / "storageB" / "v0" / "instance.lock"
    lock.parent.mkdir(parents=True)
    put_lease(lock, "elsewhere", expiry=90)
    # the acquisition retries go through the test setting: one attempt per second, about ten seconds
    second = start(app, "b", GC_STORE_DIR="storageB/v0", GC_LOCK_EXPIRY_SECONDS="6", GC_TEST_LOCK_RETRY_SECONDS="1")
    try:
        assert second.wait(timeout=30) == 1
    finally:
        stop(second)
    assert "another instance holds this storage" in second.stderr.read()
    assert os.readlink(app / "gcdata") == "old/v0/gcdata"
    assert launches(app) == []
    # nor does it create the database folder: a restore of the instance that holds the lock relies on it
    assert not (app / "storageB" / "v0" / "gcdata").exists()


def test_a_launch_on_the_same_storage_waits_for_the_lock_and_the_announcement_of_a_dead_launch_is_ignored(app):
    """On the same storage, the lock decides: the second waits, then gives up. The announcement of a dead launch
    (killed outright) stops nobody, nor does that of a copy of the folder."""
    (app / "gcdata.launcher.1.1").write_text(f"{app.resolve()}\n/other/storage\n999999\n")
    (app / "gcdata.launcher.2.2").write_text(f"/a/copy/of/the/folder\n/other/storage\n{os.getpid()}\n")
    first = start(app, "a")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        assert not (app / "gcdata.launcher.1.1").exists() and (app / "gcdata.launcher.2.2").exists()
        second = start(app, "b", GC_LOCK_EXPIRY_SECONDS="6", GC_TEST_LOCK_RETRY_SECONDS="1")
        assert second.wait(timeout=30) == 1
        assert "another instance holds this storage" in second.stderr.read()
    finally:
        stop(first)


# --- the signed restore link is on no command line, nor in any environment ---------------------------------------------

RESTORE_CURL = """#!/usr/bin/env bash
# fake curl: the restore (-K and -o) records its configuration and what ps shows, then writes an archive
dir="$(dirname "$0")/.."
out=""
args=("$@")
for (( i = 0; i < ${#args[@]}; i++ )); do
  if [ "${args[$i]}" = "-o" ]; then out="${args[$((i + 1))]}"; fi
done
echo "$@" >> "$dir/curl.txt"
case " $* " in
  *" -K "*) cat /dev/fd/3 >> "$dir/curl_config.txt"; ps -axww -o command= >> "$dir/ps.txt"
            # a failing download waits for the placeholder server to have started, so that the test sees it
            if [ -n "${DOWNLOAD_EXIT_CODE:-}" ]; then
              for _ in $(seq 1 50); do [ -s "$dir/served.txt" ] && break; sleep 0.1; done
            fi
            if [ -n "$out" ]; then echo archive > "$out"; exit "${DOWNLOAD_EXIT_CODE:-0}"; fi ;;
esac
exit 0
"""
SIGNED = "https://cellar.example.org/backup.gcbkp?X-Amz-Signature=SECRET-SIGNATURE-abcdef"


def restore_app(app):
    folder = app / "fake"
    folder.mkdir(exist_ok=True)
    (folder / "curl").write_text(RESTORE_CURL)
    (folder / "curl").chmod(0o755)
    return f"{folder}:{os.environ['PATH']}"


def test_the_signed_link_is_given_to_curl_by_a_descriptor(app):
    """The link reaches curl through a descriptor: neither the command lines seen during the restore, nor curl's
    arguments, nor the environment of `greycat restore` hold it."""
    path = restore_app(app)
    fake = app / "bin" / "greycat"
    # what ps and the environment show during the restore, then the measured behaviour of `greycat restore`
    fake.write_text(FAKE.replace(CHANGES, 'if [ "$1" = "restore" ]; then ps -axww -o command= >> "$(dirname "$0")/../ps.txt"; '
                                 'env > "$(dirname "$0")/../restore_env.txt"; fi'))
    first = start(app, "a", PATH=path, GC_MAINTENANCE="restore", GC_RESTORE_URL=SIGNED)
    try:
        assert first.wait(timeout=30) == 0, first.stderr.read()
    finally:
        stop(first)
    assert 'url = "' + SIGNED + '"' in (app / "curl_config.txt").read_text()
    assert "SECRET-SIGNATURE" not in (app / "ps.txt").read_text()
    assert "SECRET-SIGNATURE" not in (app / "curl.txt").read_text()
    assert "SECRET-SIGNATURE" not in (app / "restore_env.txt").read_text()
    assert any(line.startswith("restore") for line in launches(app))
    assert not any(line.startswith("serve") for line in launches(app))


def test_a_failed_download_stops_the_start_and_leaves_no_placeholder(app, tmp_path):
    """A failed download never exits through `set -e` without a message, which would leave the placeholder server
    (busybox) on the port, with no parent. The start stops with a message, the placeholder server is stopped and its
    randomly named folder in /tmp removed."""
    path = restore_app(app)
    folder = app / "fake"
    (folder / "busybox").write_text('#!/usr/bin/env bash\n# fake busybox: records the served folder, then waits\n'
                                    'while [ $# -gt 0 ]; do if [ "$1" = "-h" ]; then echo "$2" > "$(dirname "$0")/../served.txt"; fi; shift; done\n'
                                    'exec sleep 120\n')
    (folder / "busybox").chmod(0o755)
    first = start(app, "a", PATH=path, GC_MAINTENANCE="restore", GC_RESTORE_URL=SIGNED, DOWNLOAD_EXIT_CODE="22",
                  TMPDIR=str(tmp_path))
    try:
        assert first.wait(timeout=60) == 1
    finally:
        members = group(first.pid)
        stop(first)
    errors = first.stderr.read()
    assert "download failed" in errors and "SIGNATURE" not in errors
    served = (app / "served.txt").read_text().strip()
    assert served != "/tmp/maintenance" and served.startswith(str(tmp_path))
    assert not os.path.exists(served)
    # nothing in the group is alive after run.sh exits: neither busybox nor anything else
    assert members == [], members
    assert not any(line.startswith("serve") for line in launches(app))
    # The partial download and its empty folder are removed, so that the next restore
    # is not refused, and nothing is in place
    assert not (app / "storage" / "v0" / "gcdata.restoring").exists()
    assert list((app / "storage" / "v0" / "gcdata").iterdir()) == []


# --- GreyCat stopping on its own, run.sh exits with a failure -----------------------------------------------------------

def test_a_greycat_that_dies_makes_the_script_fail(app):
    fake = app / "bin" / "greycat"
    # a GreyCat that answers, then dies on its own after 3 s, with code 3 (see `ANSWER` in test_run.py)
    assert LISTEN in fake.read_text()
    first = start(app, "a", FAKE_DURATION_SECONDS="3", FAKE_EXIT_CODE="3")
    try:
        assert first.wait(timeout=60) == 3
    finally:
        stop(first)
    errors = first.stderr.read()
    assert "GreyCat stopped with code 3" in errors
    assert released(app / "storage" / "v0" / "instance.lock")


def test_a_greycat_stopped_because_the_lock_was_lost_makes_the_script_fail(app):
    # The lock is taken once start-up is over: the automate password set (the fake curl records it), the script has
    # left its start wait. Taken as soon as GreyCat starts, it would sometimes be seen during that wait, and the script
    # would say "stopped during start-up".
    with_token(app)
    first = start(app, "a", PATH=fake_curl(app), GC_AUTOMATE_PASSWORD=LONG("auto"))
    try:
        assert wait_for(lambda: any(json.loads(body)[0] == "automate" for body in bodies(app)))
        marker = app / "storage" / "v0" / "instance.lock"
        assert taken_by_another(marker, "b", lambda: first.poll() is not None, 30), "lock lost, the script does not stop"
        code = first.wait(timeout=5)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert code != 0 and "lock lost" in errors and "without a stop order" in errors


def test_a_requested_stop_ends_with_0(app):
    first = start(app, "a")
    try:
        assert wait_for(lambda: any(line.startswith("serve") for line in launches(app)))
        os.kill(first.pid, signal.SIGTERM)
        assert first.wait(timeout=30) == 0
    finally:
        stop(first)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
