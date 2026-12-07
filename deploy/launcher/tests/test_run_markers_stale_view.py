"""The markers beside the database are read as the volume holds them, not as this machine's cache remembers them.

An FS Bucket is mounted over NFS version 3. A machine that looked up a name while it was missing keeps it missing for
28 s after another machine has created it, for `[ -e ]`, `[ -L ]`, `readlink` and a read of the file; after `ls -A` of
the folder, the same test sees the name within 20 ms.
A compaction or a restore that did not finish, or the proof that the volume has served, written by the instance that
held the storage before, from another machine, is therefore read on a listing of the storage folder, never on a test
of its name.

These tests give the launcher such a view of the storage folder (`STALE_VIEW`, read by every bash through BASH_ENV):
a name seen missing at the latest listing of the folder stays missing for every test of that name. A stand-in for
another machine writes once: during this machine's acquisition of the lock, between the listing that lock.sh makes and
the creation of the lock's entry, or, for the database folder, just after a restore has removed it. Two models of
the client: in `dropped`, a listing also refreshes the tests of the names (nfs(5): a client that sees a folder
changed drops the names it held for it); in `kept`, a name that a test saw missing stays missing for the tests,
whatever the listings that follow show, and only a listing shows the change. The launcher decides on the listing
alone: both models give the same result.
"""
import os
import subprocess

import pytest

from test_run import (app, archive_link, fake_busybox, filled_storage, launches, start, stop,  # noqa: F401
                      wait_for)

# A machine's view of the storage folder STALE_FOLDER. Until the first listing of the folder, every test answers what
# the folder holds. Each listing (`ls` with the folder among its arguments) records, for each name of STALE_NAMES,
# whether it is there; a test of such a name (`[ -e ]`, `-f`, `-d`, `-L`, `-h`, `-s`, with or without `!`) answers
# "missing" while the record says so. With STALE_LOOKUPS=dropped a listing also refreshes those tests; with `kept`,
# a name recorded as missing stays so for the tests, whatever the listings that follow show.
# Another machine runs OTHER_MACHINE_WRITES once: after this machine's first listing of the folder
# (OTHER_MACHINE_AFTER=ls), or after its removal of the database folder (`rmdir`), which this machine then sees
# missing. With UNLISTABLE=1, every listing of the folder after that write fails, as on a volume error.
STALE_VIEW = r'''
unseen() {
  builtin [ "${1%/*}" = "$STALE_FOLDER" ] && builtin [ "$(cat "$STALE_VIEW/${1##*/}" 2> /dev/null)" = missing ]
}
[() {
  local negate=0
  if builtin [ "${1:-}" = '!' ]; then negate=1; shift; fi
  if builtin [ "$#" = 3 ] && unseen "$2"; then
    case "$1" in -e|-f|-d|-L|-h|-s) return $(( 1 - negate )) ;; esac
  fi
  if builtin [ "$negate" = 1 ]; then builtin [ ! "$@"; else builtin [ "$@"; fi
}
look() {
  local name
  for name in $STALE_NAMES; do
    if builtin [ "$STALE_LOOKUPS" = kept ] && builtin [ "$(cat "$STALE_VIEW/$name" 2> /dev/null)" = missing ]; then
      continue
    fi
    if builtin [ -e "$STALE_FOLDER/$name" ] || builtin [ -L "$STALE_FOLDER/$name" ]; then
      echo there > "$STALE_VIEW/$name"
    else
      echo missing > "$STALE_VIEW/$name"
    fi
  done
}
other_machine() {
  builtin [ "$OTHER_MACHINE_AFTER" = "$1" ] && command mkdir "$STALE_VIEW/written" 2> /dev/null || return 0
  eval "$OTHER_MACHINE_WRITES"
}
ls() {
  local argument
  for argument; do
    if builtin [ "${argument%/}" = "$STALE_FOLDER" ]; then
      if builtin [ "${UNLISTABLE:-0}" = 1 ] && builtin [ -d "$STALE_VIEW/written" ]; then
        echo "ls: $STALE_FOLDER: Input/output error" >&2
        return 2
      fi
      command ls "$@" || return
      look
      other_machine ls
      return 0
    fi
  done
  command ls "$@"
}
rmdir() {
  command rmdir "$@" || return
  if builtin [ "${!#}" = "$STALE_FOLDER/gcdata" ]; then
    echo missing > "$STALE_VIEW/gcdata"
    other_machine rmdir
  fi
}
'''


def stale_view(app, names, writes, after="ls", lookups="dropped", **more):
    """The settings that give the launcher's bash processes the view above of `storage/v0`: `names` watched, `writes`
    run once by the other machine after this machine's `after`."""
    folder = app / "storage" / "v0"
    folder.mkdir(parents=True, exist_ok=True)
    view = app / "view"
    view.mkdir()
    shim = app / "stale_view.sh"
    shim.write_text(STALE_VIEW)
    return {"BASH_ENV": str(shim), "STALE_FOLDER": os.path.realpath(folder), "STALE_VIEW": str(view),
            "STALE_NAMES": names, "STALE_LOOKUPS": lookups, "OTHER_MACHINE_AFTER": after,
            "OTHER_MACHINE_WRITES": writes, **more}


def served(app):
    return [line for line in launches(app) if line.startswith("serve")]


def outcome(process, app):
    """Waits until the launcher has ended or serves, stops it, and returns its code (None while it served) and its
    errors."""
    wait_for(lambda: process.poll() is not None or served(app), seconds=15)
    code = process.poll()
    stop(process)
    return code, process.stderr.read()


def empty_database(app):
    (app / "storage" / "v0" / "gcdata").mkdir(parents=True, exist_ok=True)


WRITE_COMPACTING = 'date -u +%FT%TZ > "$STALE_FOLDER/gcdata.compacting"'
WRITE_RESTORING = 'mkdir "$STALE_FOLDER/gcdata.restoring"'
WRITE_INITIALISED = 'date -u +%FT%TZ > "$STALE_FOLDER/initialised"'

STARTS = {
    "compaction": (filled_storage, "gcdata.compacting", WRITE_COMPACTING,
                   "gcdata.compacting was left by a compaction that did not finish: GreyCat is not started"),
    "restore": (lambda app: None, "gcdata.restoring", WRITE_RESTORING,
                "gcdata.restoring was left by a restore that did not finish: GreyCat is not started"),
    "proof of service": (empty_database, "initialised", WRITE_INITIALISED,
                         "initialised shows that a database has been served from this volume"),
}


@pytest.mark.parametrize("lookups", ["dropped", "kept"])
@pytest.mark.parametrize("marker", list(STARTS))
def test_a_marker_written_from_another_machine_stops_a_start_whose_cache_misses_it(app, marker, lookups):
    """The other machine leaves its marker during this machine's acquisition of the lock, after the listing that
    lock.sh makes: tests of the name still answer "missing". The start lists the folder again, sees the marker, and
    serves nothing. A compaction marker that only the listing shows is read as a compaction that did not finish,
    never as a name to remove."""
    prepare, name, writes, said = STARTS[marker]
    settings = stale_view(app, name, writes, lookups=lookups)
    prepare(app)
    first = start(app, "a", **settings)
    code, errors = outcome(first, app)
    assert (app / "view" / "written").is_dir(), "the other machine never wrote: the view was not used"
    assert not served(app), errors
    assert code == 1, errors
    assert said in errors, errors


RESTORES = {
    "compaction": (WRITE_COMPACTING, "ls", "gcdata.compacting",
                   "shows that a compaction did not finish on this storage"),
    "earlier restore": (WRITE_RESTORING, "ls", "gcdata.restoring",
                        "an earlier restore that did not finish left"),
    "database again": ('mkdir "$STALE_FOLDER/gcdata"', "rmdir", "gcdata",
                       "gcdata appeared again before the rename: another instance may hold the storage"),
}


@pytest.mark.parametrize("lookups", ["dropped", "kept"])
@pytest.mark.parametrize("case", list(RESTORES))
def test_a_restore_reads_the_storage_folder_again_before_each_decision(app, case, lookups):
    """A compaction marker or the folder of an earlier restore written from another machine during the acquisition of
    the lock, after its listing, or a database folder created there again just after the restore removed the empty
    one (another instance holding the storage): the restore refuses, puts nothing in place, and never nests the
    restored database in the other's."""
    writes, after, name, said = RESTORES[case]
    settings = stale_view(app, name, writes, after=after, lookups=lookups)
    empty_database(app)
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(app),
                  **settings)
    try:
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    assert (app / "view" / "written").is_dir(), "the other machine never wrote: the view was not used"
    assert first.returncode == 1, errors
    assert said in errors, errors
    assert "restore: finished" not in errors
    assert not (app / "storage" / "v0" / "gcdata" / "gcdata").exists()
    assert not (app / "storage" / "v0" / "initialised").exists()


def test_a_storage_folder_that_cannot_be_listed_stops_the_start(app):
    """The lock was acquired, then the folder can no longer be listed (a volume error): nobody can tell whether a
    marker lies in it, and the start stops without serving."""
    settings = stale_view(app, "gcdata.compacting", ":", UNLISTABLE="1")
    filled_storage(app)
    first = start(app, "a", **settings)
    code, errors = outcome(first, app)
    assert not served(app), errors
    assert code == 1, errors
    assert "cannot be listed, so nobody can tell whether gcdata.restoring lies in it" in errors, errors


def test_a_storage_folder_that_cannot_be_listed_before_the_rename_fails_the_restore_in_its_log(app):
    """The restore has removed the empty database folder, then the storage folder can no longer be listed: nobody can
    tell whether another instance created the database folder again. The restore fails, says so in maintenance.log
    (which an operator reads to know where a restore stopped), and leaves its new folder beside the storage."""
    settings = stale_view(app, "gcdata", ":", after="rmdir", UNLISTABLE="1")
    empty_database(app)
    first = start(app, "a", PATH=fake_busybox(app), GC_MAINTENANCE="restore", GC_RESTORE_URL=archive_link(app),
                  **settings)
    try:
        first.wait(timeout=20)
    finally:
        stop(first)
    errors = first.stderr.read()
    said = "restore failed: the storage folder"
    assert first.returncode == 1, errors
    assert said in errors and "appeared again before the rename" in errors, errors
    log = (app / "storage" / "v0" / "maintenance.log").read_text()
    assert said in log, log
    assert (app / "storage" / "v0" / "gcdata.restoring" / "gcdata").is_dir()
    assert not (app / "storage" / "v0" / "gcdata").exists()


def test_a_quoting_style_set_in_the_environment_hides_no_marker(app):
    """GNU ls quotes the names it writes when QUOTING_STYLE asks for it, even into a pipe: `"gcdata.compacting"`
    would not match the marker's name, and the start would serve a half-compacted database."""
    filled_storage(app)
    (app / "storage" / "v0" / "gcdata.compacting").write_text("2026-12-01T00:00:00Z\n")
    first = start(app, "a", QUOTING_STYLE="c")
    code, errors = outcome(first, app)
    assert not served(app), errors
    assert code == 1, errors
    assert "gcdata.compacting was left by a compaction that did not finish" in errors, errors


def view_lines(tmp_path, lookups, writes, script):
    """The words that `script` prints, run by bash with the view of `storage/v0` (watched name: `m`), where the other
    machine runs `writes` after the first listing."""
    for path in (tmp_path / "view").iterdir():
        path.rmdir() if path.is_dir() else path.unlink()
    env = {"PATH": os.environ["PATH"], "BASH_ENV": str(tmp_path / "stale_view.sh"),
           "STALE_FOLDER": os.path.realpath(tmp_path / "storage" / "v0"), "STALE_VIEW": str(tmp_path / "view"),
           "STALE_NAMES": "m", "STALE_LOOKUPS": lookups, "OTHER_MACHINE_AFTER": "ls", "OTHER_MACHINE_WRITES": writes}
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=10).stdout.split()


def test_the_view_answers_the_truth_until_the_folder_is_listed(tmp_path):
    """The view itself: before any listing, a test answers what the folder holds; after one, a name created by the
    other machine stays missing for the tests (`kept`), or until the next listing (`dropped`)."""
    folder = tmp_path / "storage" / "v0"
    folder.mkdir(parents=True)
    (tmp_path / "view").mkdir()
    (tmp_path / "stale_view.sh").write_text(STALE_VIEW)
    (folder / "first").touch()
    # a name there before any listing is seen, and a missing one is missing
    (folder / "m").touch()
    for lookups in ("dropped", "kept"):
        script = ('[ -e "$STALE_FOLDER/m" ] && echo before; [ ! -e "$STALE_FOLDER/m" ] || echo before-negated; '
                  '[ -e "$STALE_FOLDER/n" ] || echo n-missing')
        assert view_lines(tmp_path, lookups, ":", script) == ["before", "before-negated", "n-missing"]
    (folder / "m").unlink()
    script = ('[ -e "$STALE_FOLDER/m" ] && echo before; ls "$STALE_FOLDER" > /dev/null; '
              '[ -e "$STALE_FOLDER/m" ] || echo hidden; [ ! -f "$STALE_FOLDER/m" ] && echo hidden-negated; '
              'ls -A -- "$STALE_FOLDER"; [ -e "$STALE_FOLDER/m" ] && echo seen || echo still-hidden')
    for lookups, last in (("dropped", "seen"), ("kept", "still-hidden")):
        (folder / "m").unlink(missing_ok=True)
        lines = view_lines(tmp_path, lookups, ': > "$STALE_FOLDER/m"', script)
        assert lines[:3] == ["hidden", "hidden-negated", "first"], lines
        assert "m" in lines and lines[-1] == last, lines
