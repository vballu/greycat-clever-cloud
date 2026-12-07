"""Tests of the backup (clevercloud/backup.py), against a fake restic and a fake Oxigraph. Keys are fake test values."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "clevercloud" / "backup.py"
spec = importlib.util.spec_from_file_location("backup", SCRIPT)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)

SECRET = "test-cellar-secret"  # fake test value
S3_SECRET = "test-s3-secret"  # fake test value
PASSWORD = "test-restic-password"  # fake test value
NOW = 1_800_000_000

# A fake restic: records its arguments, working directory, repository and S3 settings, then answers from FAKE_RESTIC
# (a JSON map from the first argument to [exit code, stdout, stderr], or to a list of them: one per call, the last one
# repeated).
FAKE_RESTIC = r'''#!/usr/bin/env python3
import json, os, sys, time
answers = json.loads(os.environ.get("FAKE_RESTIC", "{}"))
if os.environ.get("FAKE_HANG") == "restic " + sys.argv[1]:
    time.sleep(20)
answer = answers.get(sys.argv[1], [0, "", ""])
if answer and isinstance(answer[0], list):
    log = os.environ["FAKE_LOG"]
    calls = [json.loads(line) for line in open(log)] if os.path.exists(log) else []
    seen = sum(1 for c in calls if c["tool"] == "restic" and c["argv"][0] == sys.argv[1])
    answer = answer[min(seen, len(answer) - 1)]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"tool": "restic", "argv": sys.argv[1:], "cwd": os.getcwd(),
                        "repository": os.environ.get("RESTIC_REPOSITORY"),
                        "key_id": os.environ.get("AWS_ACCESS_KEY_ID"),
                        "key": os.environ.get("AWS_SECRET_ACCESS_KEY"),
                        "region": os.environ.get("AWS_DEFAULT_REGION"),
                        "compression": os.environ.get("RESTIC_COMPRESSION"),
                        "files": sorted(os.listdir(".")) if sys.argv[1] == "backup" else None}) + "\n")
code, out, err = answer
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(code)
'''

# A fake Oxigraph: `backup --location L --destination D` writes D/copy, unless FAKE_OXIGRAPH_CODE is set.
FAKE_OXIGRAPH = r'''#!/usr/bin/env python3
import json, os, sys, time
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"tool": "oxigraph", "argv": sys.argv[1:],
                        "secrets": sorted(k for k in os.environ if k in ("RESTIC_PASSWORD", "CELLAR_ADDON_KEY_ID",
                                          "CELLAR_ADDON_KEY_SECRET", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                                          "OXIGRAPH_BACKUP_S3_KEY_ID", "OXIGRAPH_BACKUP_S3_KEY_SECRET"))}) + "\n")
if os.environ.get("FAKE_HANG") == "oxigraph backup":
    time.sleep(20)
if os.environ.get("FAKE_OXIGRAPH_CODE"):
    sys.stderr.write("cannot open the store\n")
    sys.exit(int(os.environ["FAKE_OXIGRAPH_CODE"]))
destination = sys.argv[sys.argv.index("--destination") + 1]
os.makedirs(destination)
open(os.path.join(destination, "copy"), "w").write("data")
'''

# The settings of the module, with the bucket of cellar, and those of backup.sh.
MODULE = {"OXIGRAPH_BACKUP_INTERVAL_HOURS": "6", "OXIGRAPH_BACKUP_MAX_AGE_HOURS": "12",
          "OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS": "24", "OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS": "6",
          "OXIGRAPH_BACKUP_KEEP_DAILY": "7", "OXIGRAPH_BACKUP_KEEP_WEEKLY": "4", "OXIGRAPH_BACKUP_KEEP_MONTHLY": "6",
          "OXIGRAPH_BACKUP_COMPRESSION": "auto", "OXIGRAPH_BACKUP_HOST": "oxigraph",
          "OXIGRAPH_BACKUP_DESTINATION": "cellar", "OXIGRAPH_BACKUP_BUCKET": "data-sets",
          "OXIGRAPH_BACKUP_PREFIX": "restic/oxigraph", "RESTIC_PASSWORD": PASSWORD,
          "CELLAR_ADDON_HOST": "cellar.example.test", "CELLAR_ADDON_KEY_ID": "TESTKEY",
          "CELLAR_ADDON_KEY_SECRET": SECRET, "OXIGRAPH_WRITABLE": "0"}
# backup.repository in place of the bucket of cellar.
S3 = {"OXIGRAPH_BACKUP_DESTINATION": "s3", "RESTIC_REPOSITORY": "s3:https://s3.example.test/backups/oxigraph",
      "OXIGRAPH_BACKUP_S3_KEY_ID": "TESTS3KEY", "OXIGRAPH_BACKUP_S3_KEY_SECRET": S3_SECRET,
      "OXIGRAPH_BACKUP_S3_REGION": "eu-west-1"}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, text in (("restic", FAKE_RESTIC), ("oxigraph", FAKE_OXIGRAPH)):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    store = tmp_path / "data" / "store"
    store.mkdir(parents=True)
    log = tmp_path / "log.jsonl"
    stamp = tmp_path / "backup.last-check"
    monkeypatch.setenv("FAKE_LOG", str(log))
    env = {**os.environ, **MODULE, "OXIGRAPH_STORE_DIR": str(store), "OXIGRAPH_BIN": str(tools / "oxigraph"),
           "RESTIC_BIN": str(tools / "restic"), "OXIGRAPH_BACKUP_LOCK": str(tmp_path / "backup.lock"),
           "OXIGRAPH_BACKUP_CHECK_STAMP": str(stamp)}

    class Setup:
        def __init__(self):
            self.env, self.store, self.stamp, self.lines = env, store, stamp, []

        def answer(self, **answers):
            monkeypatch.setenv("FAKE_RESTIC", json.dumps(answers))
            self.env["FAKE_RESTIC"] = json.dumps(answers)

        def checked_at(self, seconds):
            """The last successful check happened at seconds."""
            self.stamp.touch()
            os.utime(self.stamp, (seconds, seconds))

        def calls(self):
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

        def run(self, now=NOW, **changes):
            return backup.run_backup({**self.env, **changes}, now=now, log=self.lines.append)

    return Setup()


def snapshot_at(seconds):
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    return json.dumps([{"time": stamp, "id": "abc"}])


def test_off_runs_nothing(setup):
    assert setup.run(OXIGRAPH_BACKUP_INTERVAL_HOURS="0") == "off"
    assert setup.calls() == [] and "off" in setup.lines[0]


def test_an_absent_interval_is_refused_rather_than_read_as_off(setup):
    """The module always sets OXIGRAPH_BACKUP_INTERVAL_HOURS, 0 when the backup is off: an absent one is an error."""
    with pytest.raises(backup.BackupError, match="OXIGRAPH_BACKUP_INTERVAL_HOURS is not set"):
        setup.run(OXIGRAPH_BACKUP_INTERVAL_HOURS="")
    assert setup.calls() == []


def test_first_run_creates_the_repository_then_sends_a_copy(setup):
    setup.answer(cat=[10, "", "Fatal: repository does not exist"], snapshots=[0, "[]", ""])
    assert setup.run() == "sent"
    calls = setup.calls()
    assert [c["argv"][0] for c in calls] == ["cat", "init", "snapshots", "backup", "backup", "forget", "check"]
    assert all(c["repository"] == "s3:https://cellar.example.test/data-sets/restic/oxigraph" and c["key"] == SECRET
               and c["compression"] == "auto" for c in calls if c["tool"] == "restic")
    oxigraph = calls[3]
    assert oxigraph["tool"] == "oxigraph" and oxigraph["argv"] == [
        "backup", "--location", str(setup.store), "--destination", str(setup.store) + ".backup"]
    assert oxigraph["secrets"] == []  # Oxigraph reads the store only: no password, no key
    sent = calls[4]
    assert sent["cwd"] == str(setup.store) + ".backup" and sent["files"] == ["copy"]
    assert sent["argv"][:3] == ["backup", "--host", "oxigraph"]
    assert calls[5]["argv"] == ["forget", "--host", "oxigraph", "--prune", "--quiet", "--keep-daily", "7",
                                "--keep-weekly", "4", "--keep-monthly", "6"]
    assert calls[6]["argv"] == ["check", "--quiet", "--read-data-subset=5%"]
    assert not Path(str(setup.store) + ".backup").exists()
    assert "repository created" in setup.lines[0]
    assert setup.stamp.stat().st_mtime == NOW


def test_the_bucket_of_backup_repository_takes_its_own_keys_and_region(setup):
    setup.answer(snapshots=[0, "[]", ""])
    assert setup.run(**S3) == "sent"
    calls = [c for c in setup.calls() if c["tool"] == "restic"]
    assert all(c["repository"] == "s3:https://s3.example.test/backups/oxigraph" and c["key_id"] == "TESTS3KEY"
               and c["key"] == S3_SECRET and c["region"] == "eu-west-1" for c in calls)
    assert [c for c in setup.calls() if c["tool"] == "oxigraph"][0]["secrets"] == []


def test_compression_reaches_restic(setup):
    setup.answer(snapshots=[0, "[]", ""])
    setup.run(OXIGRAPH_BACKUP_COMPRESSION="max")
    assert {c["compression"] for c in setup.calls() if c["tool"] == "restic"} == {"max"}


def test_a_recent_snapshot_and_a_recent_check_mean_nothing_to_do(setup):
    setup.answer(snapshots=[0, snapshot_at(NOW - 3600), ""])
    setup.checked_at(NOW - 3600)
    assert setup.run() == "not due"
    assert [c["argv"][0] for c in setup.calls()] == ["cat", "snapshots"]


def test_a_check_is_due_after_its_interval_even_without_a_snapshot_to_send(setup):
    """The check follows its own interval, a setting, whether or not a snapshot is sent."""
    setup.answer(snapshots=[0, snapshot_at(NOW - 3600), ""])
    setup.checked_at(NOW - 24 * 3600)
    assert setup.run() == "not due"
    assert [c["argv"][0] for c in setup.calls()] == ["cat", "snapshots", "check"]
    assert setup.stamp.stat().st_mtime == NOW


def test_a_failed_check_leaves_the_check_due(setup):
    setup.answer(snapshots=[0, snapshot_at(NOW - 3600), ""], check=[1, "", "Fatal: repository contains errors"])
    with pytest.raises(backup.BackupError, match="restic check failed"):
        setup.run()
    assert not setup.stamp.exists()


def test_an_old_snapshot_means_a_new_one(setup):
    setup.answer(snapshots=[0, snapshot_at(NOW - 6 * 3600 - 60), ""])
    setup.checked_at(NOW)
    assert setup.run(OXIGRAPH_BACKUP_KEEP_DAILY="3", OXIGRAPH_BACKUP_KEEP_MONTHLY="0") == "sent"
    assert setup.calls()[-1]["argv"][-6:] == ["--keep-daily", "3", "--keep-weekly", "4", "--keep-monthly", "0"]


def test_a_failed_oxigraph_backup_sends_nothing(setup, monkeypatch):
    setup.answer(snapshots=[0, "[]", ""])
    monkeypatch.setenv("FAKE_OXIGRAPH_CODE", "2")
    with pytest.raises(backup.BackupError, match="oxigraph backup failed .exit code 2.: cannot open the store"):
        setup.run(FAKE_OXIGRAPH_CODE="2")
    assert "backup" not in [c["argv"][0] for c in setup.calls() if c["tool"] == "restic"]


def test_a_failed_send_stops_without_retention_and_removes_the_copy(setup):
    setup.answer(snapshots=[0, "[]", ""], backup=[1, "", "Fatal: unable to save snapshot"])
    with pytest.raises(backup.BackupError, match="restic backup failed .exit code 1.: Fatal: unable to save snapshot"):
        setup.run()
    assert "forget" not in [c["argv"][0] for c in setup.calls()]
    assert not Path(str(setup.store) + ".backup").exists()


def test_a_repository_that_cannot_be_opened_stops_the_run(setup):
    """Only a missing repository (exit code 10) is created: a wrong key or an unreachable Cellar stops the run."""
    setup.answer(cat=[12, "", "Fatal: wrong password or no key found"])
    with pytest.raises(backup.BackupError, match="cannot open the repository .exit code 12."):
        setup.run()
    assert [c["argv"][0] for c in setup.calls()] == ["cat"]


def test_a_left_over_copy_is_replaced(setup):
    old = Path(str(setup.store) + ".backup")
    old.mkdir()
    (old / "stale").write_text("old")
    setup.answer(snapshots=[0, "[]", ""])
    setup.run()
    assert [c for c in setup.calls() if c["argv"][0] == "backup" and c["tool"] == "restic"][0]["files"] == ["copy"]


def test_no_store_stops_the_run(setup):
    setup.store.rmdir()
    with pytest.raises(backup.BackupError, match="no Oxigraph store"):
        setup.run()


@pytest.mark.parametrize("name", [*MODULE, "OXIGRAPH_STORE_DIR", "OXIGRAPH_BIN", "RESTIC_BIN", "OXIGRAPH_BACKUP_LOCK",
                                  "OXIGRAPH_BACKUP_CHECK_STAMP"])
def test_a_missing_setting_stops_before_anything(setup, name):
    """The script has no defaults of its own (retention, alert age, prefix): the module sets every one."""
    with pytest.raises(backup.BackupError, match=name):
        setup.run(**{name: ""})
    assert setup.calls() == []


@pytest.mark.parametrize("name", ["RESTIC_REPOSITORY", "OXIGRAPH_BACKUP_S3_KEY_ID", "OXIGRAPH_BACKUP_S3_KEY_SECRET"])
def test_a_missing_setting_of_backup_repository_stops_before_anything(setup, name):
    with pytest.raises(backup.BackupError, match=name):
        setup.run(**{**S3, name: ""})
    assert setup.calls() == []


@pytest.mark.parametrize("changes, name", [({"OXIGRAPH_BACKUP_INTERVAL_HOURS": "six"}, "OXIGRAPH_BACKUP_INTERVAL_HOURS"),
                                           ({"OXIGRAPH_BACKUP_INTERVAL_HOURS": "-6"}, "OXIGRAPH_BACKUP_INTERVAL_HOURS"),
                                           ({"OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS": "0"},
                                            "OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS"),
                                           ({"OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS": "0"},
                                            "OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS"),
                                           ({"OXIGRAPH_BACKUP_KEEP_DAILY": "1.5"}, "OXIGRAPH_BACKUP_KEEP_DAILY"),
                                           ({"OXIGRAPH_BACKUP_DESTINATION": "disk"}, "OXIGRAPH_BACKUP_DESTINATION"),
                                           ({"CELLAR_ADDON_HOST": "a/b"}, "CELLAR_ADDON_HOST"),
                                           ({"OXIGRAPH_WRITABLE": "yes"}, "OXIGRAPH_WRITABLE"),
                                           # Defence in depth: the keys never travel over plain HTTP.
                                           ({**S3, "RESTIC_REPOSITORY": "s3:http://s3.example.test/b"},
                                            "RESTIC_REPOSITORY")])
def test_a_badly_written_setting_stops_before_anything(setup, changes, name):
    with pytest.raises(backup.BackupError, match=name):
        setup.run(**changes)
    assert setup.calls() == []


def test_the_rules_of_the_plan_are_not_checked_again(setup):
    """The compression modes, a retention that keeps a snapshot and an alert age longer than the interval are checked
    in variables.tf only: the plan alone declares them, and sets every value."""
    text = SCRIPT.read_text()
    assert '"auto", "max", "off"' not in text and "keep at least one" not in text and "limit <= every" not in text
    s = backup.settings({**setup.env, "OXIGRAPH_BACKUP_MAX_AGE_HOURS": "6", "OXIGRAPH_BACKUP_COMPRESSION": "max"})
    assert s["max_age"] == 6 and s["env"]["RESTIC_COMPRESSION"] == "max"


def test_the_script_reports_a_failure_without_any_secret(setup):
    setup.answer(cat=[1, "", "Fatal: unable to open repository"], snapshots=[1, "", "Fatal: unable to open repository"])
    done = subprocess.run([sys.executable, str(SCRIPT)], env=setup.env, capture_output=True, text=True, timeout=20)
    assert done.returncode == 1 and "backup: FAILED: restic cannot open the repository" in done.stderr
    assert SECRET not in done.stderr + done.stdout and PASSWORD not in done.stderr + done.stdout


def test_a_missing_setting_fails_the_scheduled_run_before_the_lock(setup, capsys):
    code = backup.main({**setup.env, "OXIGRAPH_BACKUP_HOST": ""}, now=NOW)
    assert code == 1 and "backup: FAILED: OXIGRAPH_BACKUP_HOST is not set" in capsys.readouterr().err
    assert not Path(setup.env["OXIGRAPH_BACKUP_LOCK"]).exists() and setup.calls() == []


def test_one_run_at_a_time(setup):
    holder = backup.locked(setup.env["OXIGRAPH_BACKUP_LOCK"])
    try:
        done = subprocess.run([sys.executable, str(SCRIPT)], env=setup.env, capture_output=True, text=True, timeout=20)
    finally:
        holder.close()
    assert done.returncode == 0 and "another run is in progress" in done.stdout and setup.calls() == []


def test_a_lock_held_longer_than_any_run_is_an_alert(setup, capsys):
    """A lock held longer than any run means a run that no deadline stopped: later runs raise an alert, never success."""
    holder = backup.locked(setup.env["OXIGRAPH_BACKUP_LOCK"], now=1_000_000)
    try:
        code = backup.main(setup.env, now=1_000_000 + backup.run_max_seconds(backup.deadlines(6)) + 1)
    finally:
        holder.close()
    assert code == 1 and "ALERT another run holds the lock" in capsys.readouterr().err and setup.calls() == []


@pytest.mark.parametrize("program", ["restic cat", "restic snapshots", "oxigraph backup", "restic backup",
                                     "restic forget", "restic check"])
def test_a_program_that_hangs_is_stopped_at_its_deadline(setup, monkeypatch, program):
    """Every program has a deadline: a frozen restic or Oxigraph never holds the lock for ever."""
    every = backup.deadlines
    monkeypatch.setattr(backup, "deadlines", lambda hours: {**every(hours), program: 1})
    monkeypatch.setenv("FAKE_HANG", program)
    setup.answer(snapshots=[0, "[]", ""])
    with pytest.raises(backup.BackupError, match=f"{program} did not finish in 1 s"):
        setup.run(FAKE_HANG=program)
    assert not Path(str(setup.store) + ".backup").exists()


def test_every_run_is_bounded():
    seconds = backup.deadlines(6)
    assert backup.run_max_seconds(seconds) > sum(seconds.values()) + seconds["restic snapshots"]
    assert backup.run_max_seconds(seconds) == 58_800  # the sum of the deadlines plus one hour
    assert set(seconds) == {"restic cat", "restic init", "restic snapshots", "oxigraph backup", "restic backup",
                            "restic forget", "restic check"}


def test_the_send_timeout_is_a_setting(setup):
    """The deadline of the send is a setting: a send of more than 6 hours can be allowed."""
    assert backup.settings({**setup.env, "OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS": "12"})["seconds"]["restic backup"] == 43_200
    assert "restic backup" not in backup.SECONDS


# --- Age of the latest snapshot, after every run ----------------------------------------------------------------------


def main(setup, capsys, **changes):
    """(exit code, stdout, stderr) of one scheduled run, at NOW."""
    code = backup.main({**setup.env, **changes}, now=NOW)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_a_recent_snapshot_after_the_run_is_no_alert(setup, capsys):
    setup.answer(snapshots=[0, snapshot_at(NOW - 3600), ""])
    setup.checked_at(NOW - 3600)
    assert main(setup, capsys)[0] == 0
    assert [c["argv"][0] for c in setup.calls()] == ["cat", "snapshots", "snapshots"]


def test_a_sent_snapshot_is_checked_then_counts_for_the_age(setup, capsys):
    setup.answer(snapshots=[[0, snapshot_at(NOW - 13 * 3600), ""], [0, snapshot_at(NOW - 60), ""]])
    code, out, _ = main(setup, capsys)
    assert code == 0 and "5% of the repository data read back and checked" in out
    assert [c["argv"][0] for c in setup.calls() if c["tool"] == "restic"][-2:] == ["check", "snapshots"]


def test_a_backup_that_fails_at_every_run_raises_an_alert(setup, capsys):
    """A backup that fails at every run raises an alert, beside its FAILED lines."""
    setup.answer(snapshots=[0, snapshot_at(NOW - 13 * 3600 - 60), ""], backup=[1, "", "Fatal: unable to save snapshot"])
    code, _, err = main(setup, capsys)
    assert code == 3
    assert "backup: FAILED: restic backup failed" in err
    assert "backup: ALERT backup too old: latest snapshot 13 hours old, limit 12 hours" in err


def test_no_snapshot_at_all_is_an_alert(setup, capsys):
    setup.answer(snapshots=[0, "[]", ""], backup=[1, "", "Fatal: unable to save snapshot"])
    code, _, err = main(setup, capsys)
    assert code == 3 and "ALERT backup too old: no snapshot yet, limit 12 hours" in err


def test_the_alert_age_is_a_setting(setup, capsys):
    setup.answer(snapshots=[0, snapshot_at(NOW - 13 * 3600), ""], backup=[1, "", "Fatal: unable to save snapshot"])
    code, _, err = main(setup, capsys, OXIGRAPH_BACKUP_MAX_AGE_HOURS="24")
    assert code == 1 and "ALERT" not in err and "FAILED" in err


def test_a_failed_integrity_check_fails_the_run(setup, capsys):
    setup.answer(snapshots=[[0, "[]", ""], [0, snapshot_at(NOW - 60), ""]],
                 check=[1, "", "Fatal: repository contains errors"])
    code, _, err = main(setup, capsys)
    assert code == 1 and "backup: FAILED: restic check failed (exit code 1): Fatal: repository contains errors" in err
    assert "ALERT" not in err


def test_an_age_that_cannot_be_read_fails_the_run(setup, capsys):
    setup.answer(snapshots=[[0, snapshot_at(NOW - 3600), ""], [1, "", "Fatal: Cellar out of reach"]])
    code, _, err = main(setup, capsys)
    assert code == 1 and "backup: FAILED: restic snapshots failed (exit code 1): Fatal: Cellar out of reach" in err


def test_an_off_backup_raises_no_alert(setup, capsys):
    assert main(setup, capsys, OXIGRAPH_BACKUP_INTERVAL_HOURS="0")[0] == 0 and setup.calls() == []


@pytest.mark.parametrize("value", ["", "twelve", "0"])
def test_an_absent_or_badly_written_alert_age_stops_before_anything(setup, capsys, value):
    code, _, err = main(setup, capsys, OXIGRAPH_BACKUP_MAX_AGE_HOURS=value)
    assert code == 1 and "OXIGRAPH_BACKUP_MAX_AGE_HOURS" in err and setup.calls() == []


def test_the_script_leaves_the_ranges_of_the_backup_to_the_plan(setup):
    """The ranges of the backup settings are checked in variables.tf only: the plan alone declares them, and the
    script checks only that a value is there, and a whole number."""
    text = SCRIPT.read_text()
    for bound in ("8760", "1000", "168"):
        assert bound not in text, bound
    seconds = backup.settings({**setup.env, "OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS": "200"})["seconds"]
    assert seconds["restic backup"] == 200 * 3600


# --- A store served read-write --------------------------------------------------------------------------------------


def test_a_store_served_read_write_is_never_backed_up(setup):
    """A store served read-write is never backed up: writes made through the gate can be missing from the snapshot,
    with no error. The run stops before Oxigraph and restic, with the reason."""
    with pytest.raises(backup.BackupError,
                       match="OXIGRAPH_WRITABLE is 1: a store served read-write is never backed up"):
        setup.run(OXIGRAPH_WRITABLE="1")
    assert setup.calls() == []


def test_a_scheduled_run_of_a_store_served_read_write_fails_with_the_reason(setup, capsys):
    code, _, err = main(setup, capsys, OXIGRAPH_WRITABLE="1")
    assert code == 1 and "backup: FAILED: OXIGRAPH_WRITABLE is 1" in err and setup.calls() == []


def module_release():
    """The Oxigraph release that the module installs, from the default of oxigraph_release (variables.tf)."""
    import re
    text = (ROOT / "variables.tf").read_text()
    block = text[text.index('variable "oxigraph_release"'):]
    return re.search(r'version = "([0-9.]+)"', block).group(1)


def test_oxigraph_backup_leaves_out_the_writes_still_in_the_journal(tmp_path):
    """Why a store served read-write is never backed up, shown with pyoxigraph.
    `oxigraph backup` opens the store read-only, then copies it (Store::open_read_only, then Store::backup, in
    cli/src/main.rs of Oxigraph). The copy leaves out the writes that RocksDB still holds in its journal, even once the
    writer has closed the store, while a read-only opening of the store itself shows them.
    Should a later release keep them, this test fails: the refusal may then be reconsidered."""
    import pyoxigraph

    assert pyoxigraph.__version__ == module_release()
    store, copy = tmp_path / "store", tmp_path / "store.backup"
    example = pyoxigraph.NamedNode("https://example.org/before-backup")
    writer = pyoxigraph.Store(str(store))
    writer.add(pyoxigraph.Quad(example, example, pyoxigraph.Literal("1")))
    writer.add(pyoxigraph.Quad(example, example, pyoxigraph.Literal("2")))
    del writer
    reader = pyoxigraph.Store.read_only(str(store))
    assert len(reader) == 2
    reader.backup(str(copy))  # what `oxigraph backup --location store --destination store.backup` does
    del reader
    assert len(pyoxigraph.Store.read_only(str(copy))) == 0
