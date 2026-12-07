"""The compaction marker (`gcdata.compacting`), and a storage folder reached through symbolic links.

`greycat defrag` writes into the storage in service. Killed, it leaves no trace, and a start would serve the storage,
perhaps half compacted. The launcher writes `gcdata.compacting` before `greycat defrag`, and removes it only once
the compaction has succeeded. While it exists, no start serves: only a new compaction (GC_MAINTENANCE=defrag) goes
ahead, and serves once it has finished.

A storage reached through a symbolic link keeps all its neighbours in one place: with some next to the link (the
compaction marker, the folder of a restore) and others next to its real folder (the lock, maintenance.log,
initialised), a start through the real path, or through another link, would see a different state, and serve. The
launcher resolves GC_STORE_DIR once,
at the start, to its real folder, and everything it writes lies in that folder: the database (`gcdata`) and its
neighbours. The resolution itself ignores an exported CDPATH, refuses a name that `cd` would read as an option, a link
whose folder is gone, a file, and the entries of the code folder that the launcher manages.
"""
import os
import shutil
import signal
import subprocess

import pytest

from conftest import holder_command, lease, lease_command, protected, remove_lease
from test_run import (DEFRAG_ENDS_CLEANLY_ON_TERM, RESTORE_ENDS_CLEANLY_ON_TERM, app, archive_link,  # noqa: F401
                      assert_nothing_in_place, fake_greycat, filled_storage, finished, launches, protected_pids, start,
                      stop, term_trap_set, wait_for, wait_or_fail)
from test_run_lock_races import group_members


def storage(app):
    return app / "storage" / "v0"


def marker(app):
    return storage(app) / "gcdata.compacting"


def served(app):
    return [line for line in launches(app) if line.startswith("serve")]


def interrupted_compaction(app, how, **settings):
    """A start with GC_MAINTENANCE=defrag whose `greycat defrag` is under way, then interrupted: by TERM to the launcher
    (`greycat defrag` exits with code 0 on it), or by KILL to the whole process group. Returns the launcher's exit code
    and its errors. The lease of a launcher killed outright is removed by the test, as its expiry would."""
    fake_greycat(app, DEFRAG_ENDS_CLEANLY_ON_TERM)
    first = start(app, "a", GC_MAINTENANCE="defrag", **settings)
    try:
        wait_or_fail(lambda: term_trap_set(app) and protected_pids_anywhere(app), first)
        if how == "TERM":
            first.send_signal(signal.SIGTERM)
        else:
            os.killpg(first.pid, signal.SIGKILL)
        first.wait(timeout=30)
    finally:
        stop(first)
    return first.returncode, first.stderr.read()


def protected_pids_anywhere(app):
    """The process IDs recorded as writing, in the server folder, wherever the storage's real folder is."""
    return protected(app)


@pytest.mark.parametrize("how", ["TERM", "KILL"])
def test_an_interrupted_compaction_leaves_its_marker_and_no_start_serves_until_a_compaction_finishes(app, how):
    filled_storage(app)
    code, errors = interrupted_compaction(app, how)
    if how == "KILL":
        remove_lease(storage(app) / "instance.lock")
    if how == "TERM":
        # the platform's stop: the launcher stops the run and exits with code 0, without serving
        assert code == 0, errors
    assert marker(app).is_file(), errors
    assert not served(app)
    # a start without maintenance refuses before anything listens on the port, and says to compact again
    fake_greycat(app)
    second = start(app, "b")
    errors = finished(second)
    assert second.returncode == 1, errors
    assert "gcdata.compacting was left by a compaction that did not finish: GreyCat is not started" in errors, errors
    assert "GC_MAINTENANCE=defrag" in errors
    assert not served(app)
    assert marker(app).is_file()
    # a restore refuses too: it says to compact again, or to remove the marker once the storage is moved aside
    third = start(app, "c", GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(app))
    errors = finished(third)
    assert third.returncode == 1, errors
    assert "restore refused: " in errors and "shows that a compaction did not finish" in errors, errors
    assert not any(line.startswith("restore") for line in launches(app))
    # a new compaction that finishes removes the marker, then serves
    fourth = start(app, "d", GC_MAINTENANCE="defrag")
    try:
        wait_or_fail(lambda: served(app), fourth)
        assert not marker(app).exists()
    finally:
        stop(fourth)
    log = (storage(app) / "maintenance.log").read_text()
    assert "compaction: finished" in log, log


def test_a_compaction_that_finishes_leaves_no_marker(app):
    filled_storage(app)
    first = start(app, "a", GC_MAINTENANCE="defrag")
    try:
        wait_or_fail(lambda: served(app), first)
        assert any(line.startswith("defrag") for line in launches(app))
        assert not marker(app).exists()
    finally:
        stop(first)


LOCK_NOT_KEPT_AT_THE_END = ("compaction failed: the lock could not be kept (no heartbeat for half its expiry)"
                            " at the end of the compaction")
LOCK_LOST_AT_THE_END = "compaction failed: the lock no longer belongs to this instance at the end of the compaction"


def test_a_compaction_whose_lock_is_lost_at_its_end_keeps_its_marker(app):
    """`greycat defrag` ends with code 0 while the keeper has told every writer to stop (its `stop` file, written
    when no heartbeat has succeeded for half the expiry): the marker stays, nothing is served, and the log gives that
    reason, without mentioning another instance. The lock is read before the run's code: whether the watcher stops the
    run on the `stop` file first or not, the reason is the same."""
    filled_storage(app)
    fake_greycat(app, 'if [ "$1" = "defrag" ]; then '
                      'for f in "$(dirname "$0")"/../gcdata.protected.*; do '
                      '[ "${f%.stop}" = "$f" ] && : > "$f.stop"; done; exit 0; fi')
    first = start(app, "a", GC_MAINTENANCE="defrag")
    errors = finished(first)
    assert first.returncode == 1, errors
    assert LOCK_NOT_KEPT_AT_THE_END in errors, errors
    assert "another instance" not in errors and "no longer belongs" not in errors, errors
    assert marker(app).is_file()
    assert not served(app)


def test_a_compaction_whose_lock_passes_to_another_instance_keeps_its_marker(app):
    """`greycat defrag` ends with code 0 after another instance has written its name into the lock's file, with no
    `stop` file: the launcher reads the lock before the run's code, keeps the marker, serves nothing, and says that
    the lock no longer belongs to this instance. A heartbeat of the keeper written just after the fake's write would
    put this instance's name back: the fake holds `b` in the lock's file, written again whenever it is gone, until
    the keeper sees it and stops the run, or for 15 s at most, as an instance that really took the lock would hold
    it. A fake that reaches the end of its 15 s leaves `ran-to-its-end` in the code folder: the
    launcher reads the lock only once the run has ended, so that file exists before the launcher exits if the keeper
    did not stop the run. The check does not depend on how fast a loaded machine runs the test."""
    filled_storage(app)
    lock = '"$f"'
    fake_greycat(app, 'if [ "$1" = "defrag" ]; then f="$(dirname "$0")"/../storage/v0/instance.lock; '
                      'end=$(( $(date +%s) + 15 )); while [ "$(date +%s)" -lt "$end" ]; do '
                      f'[ "$({holder_command(lock)})" = b ] || {lease_command(lock, "b", 600)}; '
                      'sleep 0.2; done; : > "$(dirname "$0")"/../ran-to-its-end; exit 0; fi')
    first = start(app, "a", GC_MAINTENANCE="defrag")
    errors = finished(first, seconds=25)
    assert first.returncode == 1, errors
    assert LOCK_LOST_AT_THE_END in errors, errors
    assert not (app / "ran-to-its-end").exists(), "the keeper did not stop the run: the fake ran to its end"
    assert marker(app).is_file()
    assert not served(app)
    assert not list(app.glob("gcdata.protected.*.stop"))


@pytest.mark.parametrize("maintenance", ["defrag", None])
@pytest.mark.parametrize("form", ["folder", "link"])
def test_a_marker_that_is_not_a_file_stops_every_start(app, tmp_path, form, maintenance):
    """The launcher writes the marker as a file. A folder or a link in its place is not its own: it is not written
    through, nor read as a finished compaction, by a compaction or by a start without maintenance."""
    filled_storage(app)
    if form == "folder":
        marker(app).mkdir()
    else:
        marker(app).symlink_to(tmp_path / "elsewhere")
    first = start(app, "a", GC_MAINTENANCE=maintenance)
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "gcdata.compacting is not the file a compaction writes: GreyCat is not started" in errors, errors
    assert not any(line.startswith(("defrag", "serve")) for line in launches(app))
    assert not (tmp_path / "elsewhere").exists()


# --- a storage folder reached through symbolic links ---------------------------------------------------------------

def real_folder(app):
    return app / "volume" / "store"


def linked(app, filled=True):
    """The storage folder's real folder, `volume/store` (with a database in `volume/store/gcdata` if `filled`), and two
    links to it, in two other folders: `storage/v0` and `other/v0`. Returns the three ways to name it, for
    GC_STORE_DIR."""
    real = real_folder(app)
    real.mkdir(parents=True)
    if filled:
        (real / "gcdata").mkdir()
        (real / "gcdata" / "store.bin").write_text("existing database")
    for folder in ("storage", "other"):
        (app / folder).mkdir()
        (app / folder / "v0").symlink_to(real)
    return {"first link": "storage/v0", "real path": str(real), "second link": "other/v0"}


def only_the_links(app):
    """Nothing was written beside the links: each of their folders holds its link alone."""
    for folder in ("storage", "other"):
        assert sorted(path.name for path in (app / folder).iterdir()) == ["v0"], list((app / folder).iterdir())
        assert (app / folder / "v0").is_symlink()


OTHER_WAYS = ["real path", "second link"]
QUICK_LOCK = {"GC_LOCK_EXPIRY_SECONDS": "6", "GC_TEST_LOCK_RETRY_SECONDS": "1"}


@pytest.mark.parametrize("way", OTHER_WAYS)
def test_a_storage_served_through_a_link_holds_one_lock_however_it_is_named(app, way):
    ways = linked(app)
    first = start(app, "a", GC_STORE_DIR=ways["first link"], **QUICK_LOCK)
    try:
        wait_or_fail(lambda: served(app), first)
        assert lease(real_folder(app) / "instance.lock") is not None
        only_the_links(app)
        assert os.readlink(app / "gcdata") == str((real_folder(app) / "gcdata").resolve())
        # a second instance by another name of the same storage waits for the same lock, then gives up
        second = start(app, "b", GC_STORE_DIR=ways[way], **QUICK_LOCK)
        errors = finished(second)
        assert second.returncode == 1, errors
        assert "another instance holds this storage" in errors, errors
        assert len(served(app)) == 1
        assert first.poll() is None
    finally:
        stop(first)


@pytest.mark.parametrize("way", OTHER_WAYS)
def test_a_compaction_interrupted_through_a_link_stops_a_start_by_any_other_name(app, way):
    ways = linked(app)
    code, errors = interrupted_compaction(app, "TERM", GC_STORE_DIR=ways["first link"])
    assert code == 0, errors
    assert (real_folder(app) / "gcdata.compacting").is_file(), errors
    only_the_links(app)
    fake_greycat(app)
    second = start(app, "b", GC_STORE_DIR=ways[way])
    errors = finished(second)
    assert second.returncode == 1, errors
    assert "gcdata.compacting was left by a compaction that did not finish: GreyCat is not started" in errors, errors
    assert not served(app)


@pytest.mark.parametrize("way", OTHER_WAYS)
def test_a_restore_through_a_link_is_seen_by_any_other_name(app, tmp_path, way):
    """Interrupted, its new folder lies in the real folder, and a start by any other name refuses. Finished, the
    restored database is in the real folder, the links still lead to it, and a start by any other name serves it."""
    ways = linked(app, filled=False)
    fake_greycat(app, RESTORE_ENDS_CLEANLY_ON_TERM)
    restore = {"GC_MAINTENANCE": "restore", "GC_RESTORE_URL": archive_link(tmp_path)}
    first = start(app, "a", GC_STORE_DIR=ways["first link"], **restore)
    try:
        wait_or_fail(lambda: term_trap_set(app), first)
        first.send_signal(signal.SIGTERM)
        first.wait(timeout=30)
    finally:
        stop(first)
    assert (real_folder(app) / "gcdata.restoring").is_dir()
    only_the_links(app)
    fake_greycat(app)
    second = start(app, "b", GC_STORE_DIR=ways[way])
    errors = finished(second)
    assert second.returncode == 1, errors
    assert "was left by a restore that did not finish: GreyCat is not started" in errors, errors
    assert not served(app)
    # the folder removed, a restore through the first link finishes into the real folder
    shutil.rmtree(real_folder(app) / "gcdata.restoring")
    third = start(app, "c", GC_STORE_DIR=ways["first link"], **restore)
    errors = finished(third)
    assert third.returncode == 0, errors
    assert (real_folder(app) / "gcdata" / "index.bin").read_text() == "test archive"
    assert (real_folder(app) / "initialised").is_file()
    assert "restore: finished" in (real_folder(app) / "maintenance.log").read_text()
    only_the_links(app)
    fourth = start(app, "d", GC_STORE_DIR=ways[way])
    try:
        wait_or_fail(lambda: served(app), fourth)
    finally:
        stop(fourth)
    # the proof of service lies in the real folder: emptied, the database is refused by any other name
    for item in sorted((real_folder(app) / "gcdata").rglob("*"), reverse=True):
        item.rmdir() if item.is_dir() else item.unlink()
    fifth = start(app, "e", GC_STORE_DIR=ways[way])
    errors = finished(fifth)
    assert fifth.returncode == 1, errors
    assert "shows that a database has been served from this volume" in errors, errors


@pytest.mark.parametrize("form", ["relative link", "chain of links", "names with spaces"])
def test_every_form_of_link_leads_the_neighbours_of_the_storage_to_its_real_folder(app, form):
    real = app / "vol ume" / "st ore" if form == "names with spaces" else real_folder(app)
    (real / "gcdata").mkdir(parents=True)
    (real / "gcdata" / "store.bin").write_text("existing database")
    (app / "storage").mkdir()
    if form == "relative link":
        storage(app).symlink_to(os.path.relpath(real, app / "storage"))
    elif form == "chain of links":
        (app / "middle").symlink_to(real)
        storage(app).symlink_to(app / "middle")
    else:
        storage(app).symlink_to(real)
    first = start(app, "a", GC_MAINTENANCE="defrag")
    try:
        wait_or_fail(lambda: served(app), first)
        assert lease(real / "instance.lock") is not None
        assert os.readlink(app / "gcdata") == str((real / "gcdata").resolve())
        assert "compaction: finished" in (real / "maintenance.log").read_text()
        assert sorted(path.name for path in (app / "storage").iterdir()) == ["v0"]
    finally:
        stop(first)


def test_a_link_whose_folder_is_gone_stops_the_start_and_says_why(app):
    """An unmounted volume, or a folder moved aside, leaves the link without its folder: the start stops with a
    message from the launcher, before `mkdir -p` fails on it."""
    (app / "storage").mkdir()
    storage(app).symlink_to(app / "volume" / "store")
    first = start(app, "a")
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "is a symbolic link to" in errors and "which does not exist" in errors, errors
    assert not launches(app)
    assert not (app / "volume").exists()


@pytest.mark.parametrize("form", ["file", "link to a file"])
def test_a_storage_folder_that_is_a_file_stops_the_start_and_says_why(app, form):
    """The launcher names the problem itself: `mkdir` alone would only say "File exists" for a link to a file."""
    (app / "storage").mkdir()
    if form == "file":
        storage(app).write_text("not a folder")
    else:
        (app / "a-file").write_text("not a folder")
        storage(app).symlink_to(app / "a-file")
    first = start(app, "a")
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "is a file, or a link to something other than a folder" in errors, errors
    assert not launches(app)


@pytest.mark.parametrize("form", ["link", "file"])
def test_a_database_that_is_not_a_plain_folder_in_the_storage_folder_stops_the_start(app, form):
    """The database lies in the storage folder itself. A link would take it out of the folder that the lock protects:
    two storage folders linking to one database would each hold their own lock on it."""
    storage(app).mkdir(parents=True)
    if form == "link":
        (app / "elsewhere" / "gcdata").mkdir(parents=True)
        (storage(app) / "gcdata").symlink_to(app / "elsewhere" / "gcdata")
    else:
        (storage(app) / "gcdata").write_text("not a folder")
    first = start(app, "a")
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "gcdata is not a plain folder: the database lies in the storage folder itself" in errors, errors
    assert not launches(app)
    assert lease(storage(app) / "instance.lock") is None


def everything_in(folder):
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))


def with_system(app, name):
    """A PATH in which `uname -s` answers `name`, for the launcher alone."""
    fake = app / f"uname-{name}"
    fake.mkdir()
    (fake / "uname").write_text(f'#!/usr/bin/env bash\necho {name}\n')
    (fake / "uname").chmod(0o755)
    return f"{fake}:{os.environ['PATH']}"


def test_the_names_of_the_code_folder_are_compared_exactly_outside_macos(app):
    """On a disk that compares case, `Bin` is not `bin`: outside macOS, a storage folder named `Bin/store` in the code
    folder is not refused for its name (here a `uname` that says Linux, on any system)."""
    first = start(app, "a", GC_STORE_DIR="Bin/store", PATH=with_system(app, "Linux"))
    try:
        wait_or_fail(lambda: served(app), first)
    finally:
        stop(first)


@pytest.mark.parametrize("value", ["gcdata", "./gcdata/x", "files", "webroot", "webroot/store", "gcdata.launcher.x",
                                   "the code folder's gcdata by its absolute path",
                                   "the code folder's gcdata through ..",
                                   "the code folder's files through ..", "WEBROOT/x", "bin/x", "lib", "src", "scripts"])
def test_a_storage_folder_among_what_the_launcher_manages_in_the_code_folder_leaves_nothing_behind(app, value):
    """A GC_STORE_DIR among the entries of the code folder that the launcher manages is refused before anything is
    created: a `gcdata` folder left in the code folder would make the next start, with a good setting, refused too
    ("a GreyCat started by hand here?"), and a storage in webroot/ would be served, as GreyCat serves all of webroot/
    without an account, the database's root token included. The names are not read in the text only (through `..`,
    `files` would be served and `gcdata` would leave its folder behind): they are compared on
    the resolved path, without regard to case on macOS (WEBROOT is webroot there: played here by a `uname` that
    says Darwin, on any system); the folders of the code (bin, lib, src, scripts) are
    refused too. A good setting then serves."""
    if value == "the code folder's gcdata by its absolute path":
        value = str(app / "gcdata")
    elif value.endswith("through .."):
        value = f"../{app.name}/{value.split()[3]}"
    system = {"PATH": with_system(app, "Darwin")} if value == "WEBROOT/x" else {}
    before = everything_in(app)
    first = start(app, "a", GC_STORE_DIR=value, **system)
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "in the code folder, which the launcher manages" in errors, errors
    assert not launches(app)
    assert everything_in(app) == before
    second = start(app, "b")
    try:
        wait_or_fail(lambda: served(app), second)
    finally:
        stop(second)


@pytest.mark.parametrize("through", ["a link into webroot", "the database of the gcdata link"])
def test_a_storage_folder_reached_through_a_link_into_what_the_launcher_manages_is_refused(app, through):
    """The same rule, once GC_STORE_DIR is resolved: a link into webroot/, or a storage folder strictly inside the
    database that the gcdata link of the code folder leads to, which says how to remove a link left by an earlier
    setting."""
    if through == "a link into webroot":
        (app / "webroot" / "store").mkdir(parents=True)
        (app / "storage").mkdir()
        storage(app).symlink_to(app / "webroot" / "store")
        value, said = "storage/v0", "names webroot in the code folder, which the launcher manages (GreyCat serves"
    else:
        filled_storage(app)
        (app / "gcdata").symlink_to((storage(app) / "gcdata").resolve())
        value, said = "storage/v0/gcdata/inner", "If the gcdata link was left by an earlier setting, remove it"
    before = everything_in(app)
    first = start(app, "a", GC_STORE_DIR=value)
    errors = finished(first)
    assert first.returncode == 1, errors
    assert said in errors, errors
    assert not launches(app)
    assert everything_in(app) == before


def test_a_database_that_a_gcdata_link_of_the_code_folder_leads_to_is_served(app):
    """The gcdata link of the code folder leads to the storage folder storage/v0, which holds the database
    (storage/v0/gcdata). With GC_STORE_DIR=storage/v0, the database is served: the storage folder is refused only
    strictly inside the database of the link."""
    database = filled_storage(app)
    (app / "gcdata").symlink_to(storage(app).resolve())
    first = start(app, "a")
    try:
        wait_or_fail(lambda: served(app), first)
        assert os.readlink(app / "gcdata") == str(database.resolve())
    finally:
        stop(first)


@pytest.mark.parametrize("devices", ["different", "unreadable", "unreadable on a first start"])
def test_a_volume_mounted_on_the_database_alone_is_refused(app, devices):
    """A volume mounted on GC_STORE_DIR/gcdata alone leaves the lock, `initialised` and the markers on the local
    disk: two machines would each hold their own lock on the same database. A database on another device than its
    storage folder stops the start, and so does a device number that neither form of `stat` can read: a safety check is
    never skipped. The device of the storage folder is read at every start, even before gcdata exists: the first start
    fails, not the second. A `stat` that gives gcdata its own device number, or none, stands in for the volume."""
    if devices != "unreadable on a first start":
        filled_storage(app)
    fake = app / "fake-stat"
    fake.mkdir()
    real = subprocess.run(["bash", "-c", "command -v stat"], capture_output=True, text=True).stdout.strip()
    answer = "case \"$3\" in */gcdata) echo 2 ;; *) echo 1 ;; esac\n  exit 0" if devices == "different" else "exit 1"
    (fake / "stat").write_text(f'#!/usr/bin/env bash\nif [ "$2" = "%d" ]; then\n  {answer}\nfi\nexec {real} "$@"\n')
    (fake / "stat").chmod(0o755)
    first = start(app, "a", PATH=f"{fake}:{os.environ['PATH']}")
    errors = finished(first)
    assert first.returncode == 1, errors
    if devices == "different":
        assert "is on another device than the storage folder" in errors and "mounted on gcdata alone" in errors, errors
    else:
        assert "cannot be read (stat -c %d, then stat -f %d)" in errors, errors
    assert not launches(app)
    assert lease(storage(app) / "instance.lock") is None
    if devices == "unreadable on a first start":
        assert not (storage(app) / "gcdata").exists()


@pytest.mark.parametrize("cdpath",["the code folder", "a folder with a storage of the same name"])
def test_an_exported_cdpath_changes_nothing_in_the_storage_served(app, tmp_path, cdpath):
    """With CDPATH exported, `cd` prints where it goes, and the resolved storage would be a path of two lines; with a
    folder of the same name elsewhere in CDPATH, `cd` would go there. The launcher unsets CDPATH."""
    filled_storage(app)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "storage" / "v0" / "gcdata").mkdir(parents=True)
    first = start(app, "a", CDPATH="." if cdpath == "the code folder" else str(elsewhere))
    try:
        wait_or_fail(lambda: served(app), first)
        assert os.readlink(app / "gcdata") == str((storage(app) / "gcdata").resolve())
        assert lease(storage(app) / "instance.lock") is not None
        assert [path.name for path in (elsewhere / "storage" / "v0").iterdir()] == ["gcdata"]
    finally:
        stop(first)


@pytest.mark.parametrize("value", [".//", "..//", "storage/..//", "a link to the code folder",
                                   "the code folder by its absolute path", "its parent by its absolute path"])
def test_a_storage_that_is_the_code_folder_or_holds_it_is_refused(app, value):
    """With two trailing slashes kept, `.//` would pass the check of the name and serve the code folder as the
    storage, and `..//` its parent. Trailing slashes are dropped before the check, and the resolved storage may be
    neither the code folder nor a folder that holds it, which also covers a link to the code folder and an absolute path
    to either, which the check of the name cannot see."""
    if value == "a link to the code folder":
        (app / "storage").mkdir()
        storage(app).symlink_to(app)
        value = "storage/v0"
    elif value == "the code folder by its absolute path":
        value = str(app)
    elif value == "its parent by its absolute path":
        value = str(app.parent)
    first = start(app, "a", GC_STORE_DIR=value)
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "must name a storage folder of its own" in errors, errors
    assert not launches(app)
    assert not (app / "gcdata").exists() and lease(app.parent / "instance.lock") is None


def test_a_sibling_of_the_code_folder_whose_name_starts_with_it_is_served(app):
    """`<code>2` starts with the code folder's name, but neither is it nor holds it: the refusal compares whole
    folders, with their final slash. Everything the launcher writes lies in that folder, and nowhere above it."""
    sibling = app.parent / f"{app.name}2"
    assert not sibling.exists(), "the folder beside the test is not free"
    above = sorted(path.name for path in app.parent.iterdir())
    first = start(app, "a", GC_STORE_DIR=str(sibling))
    try:
        wait_or_fail(lambda: served(app), first)
        assert os.readlink(app / "gcdata") == str((sibling / "gcdata").resolve())
        assert lease(sibling / "instance.lock") is not None
    finally:
        stop(first)
        shutil.rmtree(sibling)
    assert sorted(path.name for path in app.parent.iterdir()) == above


def test_a_storage_written_with_trailing_slashes_is_its_folder(app):
    first = start(app, "a", GC_STORE_DIR="storage/v0//")
    try:
        wait_or_fail(lambda: served(app), first)
        assert os.readlink(app / "gcdata") == str((storage(app) / "gcdata").resolve())
        assert lease(storage(app) / "instance.lock") is not None
    finally:
        stop(first)


@pytest.mark.parametrize("left", ["program", "data_0.bin", "initialised only"])
def test_a_setting_that_names_the_database_itself_is_refused_and_creates_nothing(app, left):
    """GC_STORE_DIR names the storage folder, which holds the lock, `initialised` and the database `gcdata`. Set to a
    folder that already holds a database, it would start an empty database in GC_STORE_DIR/gcdata, inside the real
    one. The start is refused, says what to do, and creates nothing; the database folder is named gcdata here, so
    GC_STORE_DIR set to its parent folder then serves the same database."""
    database = filled_storage(app)
    if left == "program":
        (database / "program").mkdir()
    elif left == "data_0.bin":
        (database / "data_0.bin").write_text("data")
    (storage(app) / "initialised").write_text("2026-11-28T00:00:00Z\n")
    before = everything_in(app)
    first = start(app, "a", GC_STORE_DIR="storage/v0/gcdata")
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "is not a storage folder of its own" in errors, errors
    assert "if the database folder is named gcdata, set GC_STORE_DIR to the folder that holds it" in errors, errors
    assert not launches(app)
    assert everything_in(app) == before
    second = start(app, "b")
    try:
        wait_or_fail(lambda: served(app), second)
        assert os.readlink(app / "gcdata") == str(database.resolve())
    finally:
        stop(second)


def test_a_storage_under_a_folder_named_gcdata_is_served(app):
    """No folder above the storage folder is judged by its name: a volume mounted on a folder named gcdata
    (`mnt/gcdata/store` here) is served."""
    first = start(app, "a", GC_STORE_DIR="mnt/gcdata/store")
    try:
        wait_or_fail(lambda: served(app), first)
    finally:
        stop(first)


def test_a_code_folder_under_a_folder_named_gcdata_is_served_with_its_default_storage(app, tmp_path_factory):
    """A code folder kept under a folder named gcdata (`…/gcdata/code`), without any setting: the default storage
    folder `store` is served."""
    code = tmp_path_factory.mktemp("outer") / "gcdata" / "code"
    shutil.copytree(app, code, symlinks=True)
    first = start(code, "a", GC_STORE_DIR=None)
    try:
        wait_or_fail(lambda: served(code), first)
        assert lease(code / "store" / "instance.lock") is not None
    finally:
        stop(first)


def test_a_storage_under_a_folder_that_holds_security_and_program_is_served(app):
    """No folder above the storage folder is judged by what it holds: a home folder with an empty `security` folder
    and a file named `program` (`home/security/`, `home/program`) is not a database, and its storage is served."""
    (app / "home" / "security").mkdir(parents=True)
    (app / "home" / "program").write_text("a file\n")
    first = start(app, "a", GC_STORE_DIR="home/store")
    try:
        wait_or_fail(lambda: served(app), first)
    finally:
        stop(first)


def test_without_a_storage_setting_everything_goes_into_store_in_the_server_folder(app):
    first = start(app, "a", GC_STORE_DIR=None)
    try:
        wait_or_fail(lambda: served(app), first)
        assert os.readlink(app / "gcdata") == str((app / "store" / "gcdata").resolve())
        assert lease(app / "store" / "instance.lock") is not None
        assert lease(app / "instance.lock") is None and not (app / "storage").exists()
    finally:
        stop(first)


def test_a_storage_named_with_a_dash_is_refused(app):
    """`cd -` goes to the previous folder: GC_STORE_DIR=- would serve the code folder as the storage."""
    first = start(app, "a", GC_STORE_DIR="-")
    errors = finished(first)
    assert first.returncode == 1, errors
    assert "GC_STORE_DIR must name a storage folder of its own" in errors, errors
    assert not launches(app)


@pytest.mark.parametrize("sync", ["succeeds", "fails", "never ends"])
def test_the_compaction_marker_reaches_the_disk_before_greycat_defrag(app, sync):
    """The marker is forced to the disk (`sync`) once written, before `greycat defrag`; a `sync` that fails stops the
    start before the compaction, and the marker stays. A `sync` that never ends (a frozen network volume) would hold
    the start, and a stop signal, for ever: it is stopped once the start wait (GC_START_TIMEOUT_SECONDS) has passed."""
    filled_storage(app)
    fake = app / "fake-sync"
    fake.mkdir()
    end = {"succeeds": "exit 0", "fails": "exit 1", "never ends": "exec tail -f /dev/null"}[sync]
    (fake / "sync").write_text('#!/usr/bin/env bash\nhere="$(dirname "$0")/.."\n'
                               '{ [ -f "$here/storage/v0/gcdata.compacting" ] && echo "sync with marker" || '
                               f'echo "sync without marker"; }} >> "$here/launches.txt"\n{end}\n')
    (fake / "sync").chmod(0o755)
    wait = {"GC_START_TIMEOUT_SECONDS": "2"} if sync == "never ends" else {}
    first = start(app, "a", GC_MAINTENANCE="defrag", PATH=f"{fake}:{os.environ['PATH']}", **wait)
    try:
        if sync == "succeeds":
            wait_or_fail(lambda: served(app), first)
            lines = launches(app)
            compaction = next(n for n, line in enumerate(lines) if line.startswith("defrag"))
            assert lines.index("sync with marker") < compaction, lines
        else:
            first.wait(timeout=30)
            # the launcher leaves nothing behind it: neither the frozen `sync`, nor its watchdog, nor anything else of
            # its process group
            assert wait_for(lambda: not group_members(first.pid, ""), 5), group_members(first.pid, "")
    finally:
        stop(first)
    if sync != "succeeds":
        errors = first.stderr.read()
        assert first.returncode == 1, errors
        said = "sync failed" if sync == "fails" else "sync did not finish within 2 s, GC_START_TIMEOUT_SECONDS"
        assert said in errors, errors
        assert launches(app) == ["sync with marker"]
        assert marker(app).is_file()
