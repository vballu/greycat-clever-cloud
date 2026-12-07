"""Backup of the Oxigraph store to a restic repository. Off while OXIGRAPH_BACKUP_INTERVAL_HOURS is 0.

The scheduled job of the repository, deploy/linux/clevercloud/cron.sh, runs it through backup.sh every 10 minutes. A
run sends nothing until the latest snapshot of this application is OXIGRAPH_BACKUP_INTERVAL_HOURS old. Then:

1. `oxigraph backup` writes a copy of the store to <store>.backup, next to the store, on the same volume. Oxigraph
   keeps serving meanwhile, read-only.
2. restic sends that copy to the repository, encrypted with RESTIC_PASSWORD. Files that did not change since the
   previous snapshot are not sent again. The send stops after OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS.
3. `restic forget --prune` keeps OXIGRAPH_BACKUP_KEEP_DAILY, _WEEKLY and _MONTHLY snapshots.
4. The copy is removed.

Then, in every run where the last successful check is older than OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS,
`restic check --read-data-subset=5%` reads 5 % of the repository data back, and checks it.

The repository (OXIGRAPH_BACKUP_DESTINATION):
  cellar  s3:https://<CELLAR_ADDON_HOST>/<OXIGRAPH_BACKUP_BUCKET>/<OXIGRAPH_BACKUP_PREFIX>, with the keys of the linked
          Cellar add-on (CELLAR_ADDON_KEY_ID, CELLAR_ADDON_KEY_SECRET);
  s3      RESTIC_REPOSITORY, an S3 bucket of the installation, with OXIGRAPH_BACKUP_S3_KEY_ID and
          OXIGRAPH_BACKUP_S3_KEY_SECRET, and OXIGRAPH_BACKUP_S3_REGION when the S3 service asks for one.

After every run, sent or not, failed or not: when the latest snapshot is older than OXIGRAPH_BACKUP_MAX_AGE_HOURS, or
there is none, the run writes "backup: ALERT backup too old" and exits with code 3. A backup that fails at every run
therefore raises an alert, instead of FAILED lines only.

A store served read-write (OXIGRAPH_WRITABLE=1) is never backed up: the run stops before anything runs. `oxigraph
backup` opens the store read-only, which the Oxigraph documentation calls undefined behaviour while another process
writes the store. The copy also leaves out the writes that RocksDB still holds in its journal (its .log files): they
are missing from the snapshot, with no error. The plan refuses backup with writable too (variables.tf).

Every setting comes from the module, or from backup.sh, and is required: the script has no value of its own, and an
absent or badly written one stops the run before anything runs, with its name. The first run creates the repository.
Any error stops the run with a non-zero exit code and a message that names what failed, never a secret. Every program
has a deadline (SECONDS below, and the send timeout): a restic or an Oxigraph that hangs is stopped, and the run fails
with its name. One run at a time: a run that finds another one running stops at once, with exit code 0 while that run
is younger than the longest possible run, and with exit code 1 and an ALERT line beyond.

Settings of the module: OXIGRAPH_BACKUP_INTERVAL_HOURS, OXIGRAPH_BACKUP_MAX_AGE_HOURS,
OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS, OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS, OXIGRAPH_BACKUP_KEEP_DAILY, _WEEKLY,
_MONTHLY, OXIGRAPH_BACKUP_COMPRESSION, OXIGRAPH_BACKUP_HOST, OXIGRAPH_BACKUP_DESTINATION and its settings above,
RESTIC_PASSWORD, OXIGRAPH_WRITABLE. Settings of backup.sh: OXIGRAPH_STORE_DIR (data/store, on the FS Bucket),
OXIGRAPH_BIN, RESTIC_BIN, OXIGRAPH_BACKUP_LOCK, OXIGRAPH_BACKUP_CHECK_STAMP.
"""

import fcntl
import json
import os
import re
import shutil
import subprocess  # nosec B404
import sys
import time
from datetime import datetime
from pathlib import Path

REPOSITORY_MISSING = 10  # exit code of restic when the repository does not exist
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Deadline of each program, in seconds, but the send, whose deadline is OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS. A deadline
# reached stops the program and fails the run.
SECONDS = {"restic cat": 300, "restic init": 300, "restic snapshots": 300, "oxigraph backup": 6 * 3600,
           "restic forget": 2 * 3600, "restic check": 3600}
CHECK_SUBSET = "5%"  # share of the repository data that restic check reads back
ALERT_TOO_OLD = 3  # exit code of a run whose latest snapshot is older than OXIGRAPH_BACKUP_MAX_AGE_HOURS
SECRETS = ("RESTIC_PASSWORD", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET", "OXIGRAPH_BACKUP_S3_KEY_ID",
           "OXIGRAPH_BACKUP_S3_KEY_SECRET", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "OXIGRAPH_PASSWORD")


class BackupError(Exception):
    pass


def text(env, name):
    """A required setting, stripped: absent or empty stops the run with its name."""
    value = str(env.get(name, "") or "").strip()
    if not value:
        raise BackupError(f"{name} is not set")
    return value


def whole(env, name, lowest):
    """A required whole number of lowest (0 or 1) or more. The ranges are declared once, in the plan (variables.tf):
    the script checks only what it needs to run."""
    raw = text(env, name)
    if not (raw.isascii() and raw.isdigit()) or int(raw) < lowest:
        raise BackupError(f"{name} is a whole number of {lowest} or more, got {raw!r}")
    return int(raw)


def interval(env):
    """OXIGRAPH_BACKUP_INTERVAL_HOURS: a whole number of hours. 0: the backup is off."""
    return whole(env, "OXIGRAPH_BACKUP_INTERVAL_HOURS", 0)


def deadlines(send_hours):
    """The deadline of each program, the send included."""
    return {**SECONDS, "restic backup": send_hours * 3600}


def run_max_seconds(seconds):
    """Longest possible run: every deadline (the snapshots are listed twice: before the send, and for the age check),
    plus a margin. A lock held longer means a run that no deadline stopped."""
    return sum(seconds.values()) + seconds["restic snapshots"] + 3600


def repository(env):
    """(restic repository, S3 environment of restic) of OXIGRAPH_BACKUP_DESTINATION. The bucket, the prefix and the
    repository come from the plan, which checks their forms; the host of the Cellar add-on comes from the platform, and
    is checked here. The repository of backup.repository is checked again to be s3:https://, as defence in depth: the
    keys never travel over plain HTTP."""
    destination = text(env, "OXIGRAPH_BACKUP_DESTINATION")
    if destination == "cellar":
        bucket, host = text(env, "OXIGRAPH_BACKUP_BUCKET"), text(env, "CELLAR_ADDON_HOST")
        prefix = text(env, "OXIGRAPH_BACKUP_PREFIX")
        if not NAME.fullmatch(host):
            raise BackupError("CELLAR_ADDON_HOST has unexpected characters")
        return f"s3:https://{host}/{bucket}/{prefix}", {
            "AWS_ACCESS_KEY_ID": text(env, "CELLAR_ADDON_KEY_ID"),
            "AWS_SECRET_ACCESS_KEY": text(env, "CELLAR_ADDON_KEY_SECRET")}
    if destination == "s3":
        address = text(env, "RESTIC_REPOSITORY")
        if not re.fullmatch(r"s3:https://[^\s]+", address):
            raise BackupError("RESTIC_REPOSITORY is an s3:https:// address: the keys never travel over plain HTTP")
        keys = {"AWS_ACCESS_KEY_ID": text(env, "OXIGRAPH_BACKUP_S3_KEY_ID"),
                "AWS_SECRET_ACCESS_KEY": text(env, "OXIGRAPH_BACKUP_S3_KEY_SECRET")}
        region = str(env.get("OXIGRAPH_BACKUP_S3_REGION", "") or "").strip()
        return address, {**keys, **({"AWS_DEFAULT_REGION": region} if region else {})}
    raise BackupError(f"OXIGRAPH_BACKUP_DESTINATION is cellar or s3, got {destination!r}")


def settings(env):
    """Everything an active run needs, checked before anything runs: each setting is set and has the right type. The rules
    between them (an alert age longer than the interval, a retention that keeps a snapshot, the compression modes, the
    forms of the names) are declared once, in the plan (variables.tf), which sets every one of them."""
    every = interval(env)
    if every == 0:
        raise BackupError("OXIGRAPH_BACKUP_INTERVAL_HOURS is 0: the backup is off")
    writable = text(env, "OXIGRAPH_WRITABLE")
    if writable == "1":
        raise BackupError("OXIGRAPH_WRITABLE is 1: a store served read-write is never backed up, because oxigraph "
                          "backup leaves out its latest writes (docs/operations.md, Limits)")
    if writable != "0":
        raise BackupError(f"OXIGRAPH_WRITABLE is 1 or 0, got {writable!r}")
    limit = whole(env, "OXIGRAPH_BACKUP_MAX_AGE_HOURS", 1)
    keep = {k: whole(env, f"OXIGRAPH_BACKUP_KEEP_{k.upper()}", 0) for k in ("daily", "weekly", "monthly")}
    compression = text(env, "OXIGRAPH_BACKUP_COMPRESSION")
    host = text(env, "OXIGRAPH_BACKUP_HOST")
    seconds = deadlines(whole(env, "OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS", 1))
    address, keys = repository(env)
    text(env, "RESTIC_PASSWORD")
    store = Path(text(env, "OXIGRAPH_STORE_DIR")).resolve()
    return {
        "every": every,
        "max_age": limit,
        "check_every": whole(env, "OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS", 1),
        "seconds": seconds,
        "run_max": run_max_seconds(seconds),
        "repository": address,
        "host": host,
        "keep": [option for k, n in keep.items() for option in (f"--keep-{k}", str(n))],
        "store": store,
        "copy": store.with_name(store.name + ".backup"),
        "oxigraph": text(env, "OXIGRAPH_BIN"),
        "restic": text(env, "RESTIC_BIN"),
        "lock": text(env, "OXIGRAPH_BACKUP_LOCK"),
        "check_stamp": Path(text(env, "OXIGRAPH_BACKUP_CHECK_STAMP")),
        "env": {**env, **keys, "RESTIC_REPOSITORY": address, "RESTIC_COMPRESSION": compression},
        # Oxigraph reads the store only: it gets no secret.
        "oxigraph_env": {k: v for k, v in env.items() if k not in SECRETS},
    }


def bounded(run, seconds, what, command, **options):
    """run(command), stopped after seconds[what]: a deadline reached is a BackupError that names the program."""
    try:
        return run(command, capture_output=True, text=True, timeout=seconds[what], **options)  # nosec B603
    except subprocess.TimeoutExpired:
        raise BackupError(f"{what} did not finish in {seconds[what]} s: stopped") from None


class Restic:
    def __init__(self, s, run=subprocess.run):
        self.s, self.run = s, run

    def call(self, *args, cwd=None):
        return bounded(self.run, self.s["seconds"], f"restic {args[0]}", [self.s["restic"], *args], env=self.s["env"],
                       cwd=cwd)

    def checked(self, what, *args, cwd=None):
        done = self.call(*args, cwd=cwd)
        if done.returncode != 0:
            raise BackupError(f"restic {what} failed (exit code {done.returncode}): {last_line(done.stderr)}")
        return done.stdout

    def ensure_repository(self, log):
        done = self.call("cat", "config")
        if done.returncode == REPOSITORY_MISSING:
            self.checked("init", "init")
            log("backup: repository created")
        elif done.returncode != 0:
            raise BackupError(f"restic cannot open the repository (exit code {done.returncode}): {last_line(done.stderr)}")

    def latest(self):
        """Time of the latest snapshot of this host, in seconds since the epoch, or None."""
        snapshots = json.loads(self.checked("snapshots", "snapshots", "--host", self.s["host"], "--latest", "1",
                                            "--json") or "[]")
        if not snapshots:
            return None
        return max(datetime.fromisoformat(s["time"].replace("Z", "+00:00")).timestamp() for s in snapshots)


def last_line(text):
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:200] if lines else "no message"


def check_due(s, now):
    """True when no check succeeded within the last OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS."""
    try:
        return now - s["check_stamp"].stat().st_mtime >= s["check_every"] * 3600
    except FileNotFoundError:
        return True


def run_backup(env, now=None, run=subprocess.run, log=print):
    """One run. Returns what it did: "off", "not due" or "sent"."""
    if interval(env) == 0:
        log("backup: off (OXIGRAPH_BACKUP_INTERVAL_HOURS is 0)")
        return "off"
    s = settings(env)
    if not s["store"].is_dir():
        raise BackupError(f"no Oxigraph store at {s['store']}")
    restic = Restic(s, run)
    restic.ensure_repository(log)
    now = time.time() if now is None else now
    latest = restic.latest()
    if latest is not None and now - latest < s["every"] * 3600:
        log(f"backup: not due, latest snapshot {int((now - latest) / 60)} min old")
        done = "not due"
    else:
        if s["copy"].exists():
            shutil.rmtree(s["copy"])
        try:
            copied = bounded(run, s["seconds"], "oxigraph backup", [s["oxigraph"], "backup", "--location",
                                                                    str(s["store"]), "--destination", str(s["copy"])],
                             env=s["oxigraph_env"])
            if copied.returncode != 0:
                raise BackupError(f"oxigraph backup failed (exit code {copied.returncode}): {last_line(copied.stderr)}")
            restic.checked("backup", "backup", "--host", s["host"], "--tag", "oxigraph", "--quiet", ".", cwd=s["copy"])
            log(f"backup: snapshot of {s['store'].name} sent")
            restic.checked("forget", "forget", "--host", s["host"], "--prune", "--quiet", *s["keep"])
            log("backup: retention applied (" + " ".join(s["keep"]) + ")")
        finally:
            shutil.rmtree(s["copy"], ignore_errors=True)
        done = "sent"
    if check_due(s, now):
        restic.checked("check", "check", "--quiet", f"--read-data-subset={CHECK_SUBSET}")
        s["check_stamp"].parent.mkdir(parents=True, exist_ok=True)
        s["check_stamp"].touch()
        os.utime(s["check_stamp"], (now, now))
        log(f"backup: {CHECK_SUBSET} of the repository data read back and checked")
    return done


def too_old(env, now=None, run=subprocess.run):
    """The alert text when the latest snapshot of this host is older than OXIGRAPH_BACKUP_MAX_AGE_HOURS, or there is
    none; None when it is recent enough, or the backup is off. A restic that cannot list the snapshots is a
    BackupError."""
    if interval(env) == 0:
        return None
    s = settings(env)
    latest = Restic(s, run).latest()
    if latest is None:
        return f"backup too old: no snapshot yet, limit {s['max_age']} hours"
    age = (time.time() if now is None else now) - latest
    if age >= s["max_age"] * 3600:
        return f"backup too old: latest snapshot {int(age // 3600)} hours old, limit {s['max_age']} hours"
    return None


def locked(path, now=None):
    """An exclusive lock on path, or None when another run holds it. The holder writes its start time in the file."""
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{int(time.time() if now is None else now)}\n")
    handle.flush()
    return handle


def holder_age(path, now=None):
    """Seconds since the run that holds the lock started, or None when the file does not say yet."""
    try:
        started = Path(path).read_text().strip()
    except OSError:
        return None
    if not (started.isascii() and started.isdigit()):
        return None
    return int(time.time() if now is None else now) - int(started)


def main(env=os.environ, now=None):
    try:
        if interval(env) == 0:
            print("backup: off (OXIGRAPH_BACKUP_INTERVAL_HOURS is 0)", flush=True)
            return 0
        s = settings(env)
    except BackupError as error:
        print(f"backup: FAILED: {error}", file=sys.stderr, flush=True)
        return 1
    Path(s["lock"]).parent.mkdir(parents=True, exist_ok=True)
    handle = locked(s["lock"], now)
    if handle is None:
        # No time yet: the holder took the lock this very moment, and writes its start time next.
        age = holder_age(s["lock"], now) or 0
        if age > s["run_max"]:
            print(f"backup: ALERT another run holds the lock {s['lock']} since {age} s, longer than any run can last "
                  f"({s['run_max']} s): stop that process, then the next run starts again", file=sys.stderr, flush=True)
            return 1
        print(f"backup: another run is in progress since {age} s, nothing done", flush=True)
        return 0
    try:
        failed = False
        try:
            run_backup(env, now=now, log=lambda line: print(line, flush=True))
        except BackupError as error:
            print(f"backup: FAILED: {error}", file=sys.stderr, flush=True)
            failed = True
        # The age is checked after every run, a failed one too: a backup that fails at every run raises an alert.
        try:
            alert = too_old(env, now)
        except BackupError as error:
            if not failed:
                print(f"backup: FAILED: {error}", file=sys.stderr, flush=True)
            return 1
    finally:
        handle.close()
    if alert:
        print(f"backup: ALERT {alert}", file=sys.stderr, flush=True)
        return ALERT_TOO_OLD
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
