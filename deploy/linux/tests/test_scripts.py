"""Tests of the scripts that run on the applications (clevercloud/), offline.

Each test makes a repository folder of its own, as the platform deploys it, and runs the scripts there, with:
  - clevercloud/ in deploy/linux, and a fake launcher in deploy/launcher: the real assemble.sh and project.sh, and
    launcher files that only print what they receive;
  - a program of the repository, examples/hello, and a fake program repository, for a program kept elsewhere;
  - fake platform commands first in PATH: mountpoint (FAKE_MOUNTS lists the mounted folders), restic;
  - a fake restic release archive for the build of the backup application.
Every password and token here is a fake test value, not a secret.
"""

import base64
import bz2
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECONDS = 20  # longest run of one script

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
LAUNCHER = ROOT.parent / "launcher"


def write(path, text, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.test",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, env={**os.environ, **GIT_ENV}, timeout=SECONDS).stdout.strip()


def repository(path, files):
    """A git repository at one commit holding files: (file:// address, commit)."""
    for name, text in files.items():
        write(path / name, text, name.endswith(".sh"))
    git("init", "-q", "-b", "main", cwd=path)
    git("add", ".", cwd=path)
    git("commit", "-q", "-m", "one", cwd=path)
    return f"file://{path}", git("rev-parse", "HEAD", cwd=path)


FAKE_LAUNCHER = {
    # Like the launcher: it places itself in the server folder, loads the files of the launcher, and reads
    # scripts/project.sh.
    "run.sh": "#!/usr/bin/env bash\nset -euo pipefail\ncd \"$(dirname \"$0\")/..\"\n"
              "source ./scripts/switch.sh\nsource ./scripts/alive.sh\n"
              "source ./scripts/project.sh\n"
              "echo \"launcher in $(basename \"$PWD\") GC_STORE_DIR=$GC_STORE_DIR accounts=$PROJECT_ACCOUNTS"
              " admin=$PROJECT_ADMIN_ROLE check=$PROJECT_START_CHECK backups=$PROJECT_BACKUPS"
              " auth=${PROGRAM_AUTHENTICATION-unset}\"\n",
    # Like the build of the launcher: it runs in the server folder and reads scripts/project.sh.
    "build.sh": "#!/usr/bin/env bash\nsource ./scripts/project.sh\n"
                "echo \"launcher build in $(basename \"$PWD\") with $(ls scripts | tr '\\n' ' ')"
                "hook=$PROJECT_BUILD_HOOK auth=${PROGRAM_AUTHENTICATION-unset}\"\nexit \"${FAKE_BUILD_CODE:-0}\"\n",
    "lock.sh": "#!/usr/bin/env bash\nsource \"$(dirname \"$0\")/alive.sh\"\n",
    "alive.sh": "#!/usr/bin/env bash\n",
    "switch.sh": "#!/usr/bin/env bash\n",
    "warmup.sh": "#!/usr/bin/env bash\n",
    "install_greycat.sh": "#!/usr/bin/env bash\n",
    "greycat_checksums.txt": "# checksums\n",
}

# The program of this repository that the tests deploy.
HELLO = {"project.gcl": "// hello\n", "src/hello.gcl": "fn main() {}\n"}

FAKE_PROGRAM = {
    "server/project.gcl": "// a program of its own\n",
    "server/src/main.gcl": "fn main() {}\n",
    "README.md": "outside the folder\n",
}

# mountpoint: FAKE_MOUNTS lists the mounted folders, or the file mounts next to it when FAKE_MOUNTS is not set (the
# scheduled job runs its halves in an emptied environment).
FAKE_MOUNTPOINT = """#!/usr/bin/env bash
[ "$1" = -q ] || exit 2
mounts="${FAKE_MOUNTS-$(cat "$(dirname "$0")/mounts" 2>/dev/null || true)}"
for m in $mounts; do [ "$m" = "$2" ] && exit 0; done
exit 1
"""

# greycat: "call ... runtime::Runtime::backup_full" writes a new archive into store/backups, the default folder of the
# launcher, or fails. It runs in server/. FAKE_GREYCAT_MTIME: the date it gives the archive ([[CC]YY]MMDDhhmm), as a
# volume whose dates are coarser than the call would.
FAKE_GREYCAT = """#!/usr/bin/env bash
echo "greycat $*" >> "${FAKE_LOG:-/dev/null}"
[ "${FAKE_GREYCAT_FAIL:-0}" = 0 ] || exit 1
case "$*" in *runtime::Runtime::backup_full*) ;; *) exit 1 ;; esac
f="$PWD/../store/backups/backup-$(date +%s)-$RANDOM.gcbkp"
echo "archive $RANDOM" > "$f"
[ -z "${FAKE_GREYCAT_MTIME:-}" ] || touch -t "$FAKE_GREYCAT_MTIME" "$f"
echo "\\"$f\\""
"""

# restic: a repository kept as a JSON list of snapshots in FAKE_RESTIC_STATE. Each snapshot keeps its content, which
# dump writes back. FAKE_RESTIC_SLEEP: seconds that every call waits first, for the bounds and the stop signals.
FAKE_RESTIC = r'''#!/usr/bin/env python3
import datetime, hashlib, json, os, subprocess, sys, time
state = os.environ["FAKE_RESTIC_STATE"]
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("restic " + " ".join(args) + "\n")
for name in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
    if not os.environ.get(name):
        sys.exit(f"restic: {name} missing")
if os.environ.get("FAKE_RESTIC_SEEN"):
    with open(os.environ["FAKE_RESTIC_SEEN"], "w") as seen:
        json.dump({n: os.environ.get(n) for n in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION",
                                                  "RESTIC_COMPRESSION")}, seen)
time.sleep(float(os.environ.get("FAKE_RESTIC_SLEEP", "0")))
snapshots = json.load(open(state)) if os.path.exists(state) else None
def save():
    json.dump(snapshots, open(state, "w"))
def values(flag):
    return [args[i + 1] for i, a in enumerate(args) if a == flag]
def matching():
    # As in restic 0.20.0: each --tag is a list of tags separated by commas, that a snapshot must all hold; several
    # --tag options are alternatives, and a snapshot that matches one of them is listed.
    lists = [set(t.split(",")) for t in values("--tag")]
    return [s for s in snapshots if s["hostname"] in values("--host")
            and (not lists or any(wanted <= set(s["tags"]) for wanted in lists))]
def when(s):
    return datetime.datetime.fromisoformat(s["time"])
if args[:2] == ["cat", "config"]:
    sys.exit(10 if snapshots is None else int(os.environ.get("FAKE_RESTIC_CONFIG_CODE", "0")))
if args[0] == "init":
    if snapshots is not None or os.environ.get("FAKE_RESTIC_INIT_CODE"):
        sys.exit(int(os.environ.get("FAKE_RESTIC_INIT_CODE", "1")))
    snapshots = []
    save()
    sys.exit(0)
if snapshots is None:
    sys.exit("restic: repository does not exist")
if args[0] == "snapshots":
    if os.environ.get("FAKE_RESTIC_SNAPSHOTS_CODE"):
        sys.exit(int(os.environ["FAKE_RESTIC_SNAPSHOTS_CODE"]))
    found = sorted(matching(), key=when)
    if "--latest" in args:
        found = found[-int(values("--latest")[0]):]
    print(json.dumps(found))
elif args[0] == "backup":
    command = args[args.index("--") + 1:]
    run = subprocess.run(command, capture_output=True)
    if run.returncode != 0:
        sys.stderr.write(run.stderr.decode())
        sys.exit(1)
    # --time: "YYYY-MM-DD hh:mm:ss" in the local time zone, UTC here (TZ=UTC); now without it.
    given = values("--time")
    moment = (datetime.datetime.strptime(given[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
              if given else datetime.datetime.now(datetime.timezone.utc))
    snapshots.append({"time": moment.isoformat(),
                      "hostname": values("--host")[0], "tags": [t for v in values("--tag") for t in v.split(",")],
                      "sha256": hashlib.sha256(run.stdout).hexdigest(),
                      "id": hashlib.sha256(run.stdout).hexdigest()[:8], "content": run.stdout.decode("latin-1")})
    save()
elif args[0] == "dump":
    (found,) = [s for s in snapshots if s["id"] == args[1]]
    if args[2:] != ["/greycat.gcbkp"]:
        sys.exit("restic: no such file " + " ".join(args[2:]))
    sys.stdout.buffer.write(found["content"].encode("latin-1"))
elif args[0] == "forget":
    if os.environ.get("FAKE_RESTIC_FORGET_CODE"):
        sys.exit(int(os.environ["FAKE_RESTIC_FORGET_CODE"]))
    # As in restic 0.20.0, for the snapshots that match --host and --tag (one group, by host): each --keep-<period> N
    # keeps the most recent snapshot of each of the N most recent periods that hold one, and, while fewer than N
    # periods hold one, the oldest snapshot too (two snapshots of one day, with --keep-daily 7, are both kept); the
    # others are removed.
    periods = {"--keep-daily": "%Y-%m-%d", "--keep-weekly": "%G-%V", "--keep-monthly": "%Y-%m"}
    candidates = sorted(matching(), key=when, reverse=True)
    kept = set()
    for flag, form in periods.items():
        allowed = int((values(flag) or ["0"])[0])
        seen = []
        for s in candidates:
            period = when(s).strftime(form)
            if period not in seen and len(seen) < allowed:
                seen.append(period)
                kept.add(s["id"])
        if candidates and 0 < len(seen) < allowed:
            kept.add(candidates[-1]["id"])
    removed = {s["id"] for s in candidates} - kept
    snapshots = [s for s in snapshots if s["id"] not in removed]
    save()
elif args[0] == "check":
    sys.exit(int(os.environ.get("FAKE_RESTIC_CHECK_CODE", "0")))
else:
    sys.exit("restic: unexpected " + " ".join(args))
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def group_gone(group):
    """True once no process of the group remains, within 5 s: the processes left by a killed script are reaped by
    the system, not by the test."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass  # macOS, while only killed processes not yet reaped are left in the group
        time.sleep(0.05)
    return False


def end_group(process):
    """Kills every process that the script of process started, then checks that none is left. Killing the script
    alone would leave its health server up for hours, reachable from the network."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # PermissionError: macOS, only ended processes are left
        pass
    process.wait(timeout=SECONDS)
    for stream in (process.stdout, process.stderr):
        if stream:
            stream.close()
    assert group_gone(process.pid), f"processes of the script {process.args} are still running"


class App:
    """A deployed repository: root, its root folder; home, deploy/linux, where the scripts work. It holds
    clevercloud/, a fake launcher in deploy/launcher, the program examples/hello, and what the platform would give.
    Each script runs in a process group of its own, killed whole when the test ends, whatever its result."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.root = tmp_path / "app"
        self.home = self.root / "deploy" / "linux"
        shutil.copytree(ROOT / "clevercloud", self.home / "clevercloud")
        for name, text in FAKE_LAUNCHER.items():
            write(self.root / "deploy" / "launcher" / name, text, name.endswith(".sh"))
        for name in ("assemble.sh", "project.sh"):
            shutil.copy2(LAUNCHER / name, self.root / "deploy" / "launcher" / name)
        for name, text in HELLO.items():
            write(self.root / "examples" / "hello" / name, text)
        self.bin = tmp_path / "fakebin"
        write(self.bin / "mountpoint", FAKE_MOUNTPOINT, True)
        # The scripts with #!/bin/bash -l read the profile of the system, which may set PATH afresh: on Linux, the real
        # mountpoint would then come first, and the scheduled job would find no mount. The profile of HOME runs after it
        # and puts the fake commands first again.
        write(tmp_path / ".bash_profile", f'export PATH="{self.bin}:$PATH"\n')
        self.log = tmp_path / "calls.log"
        self.log.touch()
        self.processes = []
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path), "FAKE_LOG": str(self.log),
            "TMPDIR": str(tmp_path), "SCENARIO_NAME": "greycat", **GIT_ENV,
            # The health server of the tests listens on the loopback only, never on the network of the machine.
            "SCENARIO_TEST_HEALTH_BIND": "127.0.0.1",
        }

    def start(self, script, *args, merged=True, **env):
        """The script with args, started in a process group of its own. merged: its errors go to its output."""
        process = subprocess.Popen([str(self.home / "clevercloud" / script), *args], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT if merged else subprocess.PIPE, text=True,
                                   env={**self.env, **env}, cwd=self.tmp, start_new_session=True)
        self.processes.append(process)
        return process

    def run(self, script, *args, **env):
        process = self.start(script, *args, merged=False, **env)
        stdout, stderr = process.communicate(timeout=SECONDS)  # past it, the test fails and its end kills the group
        return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)

    def end(self):
        for process in self.processes:
            end_group(process)

    def calls(self):
        return self.log.read_text().splitlines()


@pytest.fixture
def app(tmp_path):
    application = App(tmp_path)
    yield application
    application.end()


@pytest.fixture
def program(tmp_path):
    return repository(tmp_path / "program-repository", FAKE_PROGRAM)


ACCOUNTS = {"PROGRAM_ACCOUNTS": "sensor:sensor:GC_SENSOR_PASSWORD reader:reader:GC_READER_PASSWORD"
                                 " dashboard:reader:GC_DASHBOARD_PASSWORD",
            "GC_SENSOR_PASSWORD": "test-sensor-password", "GC_READER_PASSWORD": "test-reader-password",
            "GC_DASHBOARD_PASSWORD": "test-dashboard-password"}


def build_env(**changes):
    return {"SCENARIO_ROLE": "greycat", "PROGRAM_FOLDER": "examples/hello", **changes}


# --- build.sh ---------------------------------------------------------------------------------------------------------

def test_build_assembles_the_server_folder_from_the_program_and_the_launcher(app):
    run = app.run("build.sh", **build_env())
    assert run.returncode == 0, run.stderr
    assert "program in the folder examples/hello of this repository" in run.stdout
    server = app.home / "server"
    assert (server / "project.gcl").read_text() == HELLO["project.gcl"]
    assert (server / "src" / "hello.gcl").is_file()
    assert sorted(p.name for p in (server / "scripts").iterdir()) == sorted(
        "build.sh install_greycat.sh greycat_checksums.txt run.sh lock.sh alive.sh switch.sh warmup.sh"
        " project.sh".split())
    assert (server / "scripts" / "project.sh").read_text() == (LAUNCHER / "project.sh").read_text()
    assert "launcher build in server with" in run.stdout


def test_build_gives_the_build_hook_of_the_program_to_the_launcher(app):
    run = app.run("build.sh", **build_env(PROGRAM_BUILD_HOOK="hooks/write_tests.sh"))
    assert run.returncode == 0, run.stderr
    assert "hook=hooks/write_tests.sh" in run.stdout


def test_build_stops_when_the_launcher_build_fails(app):
    run = app.run("build.sh", **build_env(), FAKE_BUILD_CODE="1")
    assert run.returncode == 1


def test_build_fetches_a_program_of_its_own_repository(app, program):
    run = app.run("build.sh", **build_env(PROGRAM_REPOSITORY=program[0], PROGRAM_COMMIT=program[1],
                                          PROGRAM_FOLDER="server"))
    assert run.returncode == 0, run.stderr
    assert git("rev-parse", "HEAD", cwd=app.home / "program") == program[1]
    assert (app.home / "server" / "project.gcl").read_text() == "// a program of its own\n"
    assert (app.home / "server" / "src" / "main.gcl").is_file() and not (app.home / "server" / "README.md").exists()
    assert not (app.home / "server" / ".git").exists()


def test_build_refuses_a_program_commit_missing_from_its_repository(app, program):
    run = app.run("build.sh", **build_env(PROGRAM_REPOSITORY=program[0], PROGRAM_COMMIT="1" * 40,
                                          PROGRAM_FOLDER="server"))
    assert run.returncode == 1 and "cannot be fetched" in run.stderr
    assert "launcher build" not in run.stdout


@pytest.mark.parametrize("changes, message", [
    ({"PROGRAM_FOLDER": ""}, "PROGRAM_FOLDER"),
    ({"PROGRAM_FOLDER": "/etc"}, "PROGRAM_FOLDER"),
    ({"PROGRAM_FOLDER": "examples/../.."}, "goes out of its repository"),
    ({"PROGRAM_FOLDER": "."}, "not a folder of a program"),
    ({"PROGRAM_FOLDER": "deploy/linux"}, "not a folder of a program"),
    ({"PROGRAM_FOLDER": "scripts/x"}, "not a folder of a program"),
    ({"PROGRAM_FOLDER": "tests/x"}, "not a folder of a program"),
    ({"PROGRAM_FOLDER": "docs/x"}, "not a folder of a program"),
    ({"PROGRAM_FOLDER": "examples"}, "project.gcl is missing"),
    ({"PROGRAM_COMMIT": "0" * 40}, "without PROGRAM_REPOSITORY"),
    ({"PROGRAM_REPOSITORY": "ssh://host/repo", "PROGRAM_COMMIT": "0" * 40}, "PROGRAM_REPOSITORY"),
])
def test_build_refuses_bad_settings(app, changes, message):
    run = app.run("build.sh", **build_env(**changes))
    assert run.returncode == 1 and message in run.stderr, run.stderr
    assert "launcher build" not in run.stdout


def test_build_refuses_a_program_that_holds_a_name_of_the_launcher(app):
    # deploy/launcher/tests/test_assemble.py checks every reserved name: here, the refusal stops the build.
    write(app.root / "examples" / "hello" / "scripts" / "x.sh", "x")
    run = app.run("build.sh", **build_env())
    assert run.returncode == 1 and "the program holds scripts," in run.stderr, run.stderr
    assert "launcher build" not in run.stdout


def record_arguments(app):
    """timeout and git replaced by wrappers that write their arguments, and what git finds in GIT_CONFIG_GLOBAL, to
    FAKE_LOG before running the real command: a read token must never be on a command line."""
    for name in ("timeout", "git"):
        real = shutil.which(name)
        assert real, f"{name} is missing on this machine"
        seen = ('; if [ -f "${GIT_CONFIG_GLOBAL:-}" ]; then echo "git config $(stat -c %a "$GIT_CONFIG_GLOBAL" 2>/dev/null'
                ' || stat -f %Lp "$GIT_CONFIG_GLOBAL") $(grep -c extraHeader "$GIT_CONFIG_GLOBAL")" >> "$FAKE_LOG"; fi'
                if name == "git" else "")
        write(app.bin / name, f'#!/usr/bin/env bash\nprintf "{name} %s\\n" "$*" >> "$FAKE_LOG"{seen}\n'
                              f'exec "{real}" "$@"\n', True)


def test_build_keeps_the_read_token_off_every_command_line(app, program, tmp_path):
    record_arguments(app)
    token = "reader:test-program-token"
    run = app.run("build.sh", **build_env(PROGRAM_REPOSITORY=program[0], PROGRAM_COMMIT=program[1],
                                          PROGRAM_FOLDER="server", PROGRAM_AUTHENTICATION=token))
    assert run.returncode == 0, run.stderr
    calls = app.calls()
    assert sum(c.startswith("timeout 600 env") and " fetch " in c for c in calls) == 1, calls
    encoded = base64.b64encode(token.encode()).decode()
    assert not any(token in c or encoded in c for c in calls), calls
    # git read the header from a file of mode 600, removed after the command.
    assert "git config 600 1" in calls, calls
    assert not list(tmp_path.rglob("git-credentials.*"))


def test_build_of_the_launcher_never_sees_the_read_token(app, program):
    run = app.run("build.sh", **build_env(PROGRAM_REPOSITORY=program[0], PROGRAM_COMMIT=program[1],
                                          PROGRAM_FOLDER="server", PROGRAM_AUTHENTICATION="reader:test-program-token"))
    assert run.returncode == 0, run.stderr
    assert "auth=unset" in run.stdout and "test-program-token" not in run.stdout, run.stdout


def test_build_replaces_a_previous_server_folder(app):
    write(app.home / "server" / "stale", "old")
    run = app.run("build.sh", **build_env())
    assert run.returncode == 0, run.stderr
    assert not (app.home / "server" / "stale").exists()


def test_build_refuses_an_unknown_role(app):
    run = app.run("build.sh", **build_env(SCENARIO_ROLE="other"))
    assert run.returncode == 1 and "greycat or backup" in run.stderr


def restic_release(tmp_path, content=b"#!/bin/sh\necho restic fake\n"):
    """A local release folder with a fake restic archive: (file:// base, SHA-256 of the archive)."""
    base = tmp_path / "releases"
    archive = base / "v0.20.0" / "restic_0.20.0_linux_amd64.bz2"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(bz2.compress(content))
    return f"file://{base}", hashlib.sha256(archive.read_bytes()).hexdigest()


def test_backup_build_installs_the_verified_restic(app, tmp_path):
    base, digest = restic_release(tmp_path)
    run = app.run("build.sh", SCENARIO_ROLE="backup", RESTIC_VERSION="0.20.0", RESTIC_SHA256=digest,
                  SCENARIO_TEST_RESTIC_DOWNLOAD_BASE=base)
    assert run.returncode == 0, run.stderr
    assert (app.home / "bin" / "restic").stat().st_mode & 0o111
    assert "checksum verified" in run.stdout


def test_backup_build_refuses_a_wrong_checksum(app, tmp_path):
    base, _ = restic_release(tmp_path)
    run = app.run("build.sh", SCENARIO_ROLE="backup", RESTIC_VERSION="0.20.0", RESTIC_SHA256="0" * 64,
                  SCENARIO_TEST_RESTIC_DOWNLOAD_BASE=base)
    assert run.returncode == 1 and "does not match RESTIC_SHA256" in run.stderr
    assert not (app.home / "bin" / "restic").exists()


@pytest.mark.parametrize("version", ["0.16.4", "1.0.0", "0.20"])
def test_backup_build_refuses_a_restic_release_that_the_plan_refuses(app, tmp_path, version):
    # The plan asks for 0.17.0 or a later 0.x release (backup --stdin-from-command); a version of three numbers is not
    # enough for the build.
    base, digest = restic_release(tmp_path)
    run = app.run("build.sh", SCENARIO_ROLE="backup", RESTIC_VERSION=version, RESTIC_SHA256=digest,
                  SCENARIO_TEST_RESTIC_DOWNLOAD_BASE=base)
    assert run.returncode == 1 and "RESTIC_VERSION is not 0.17.0 or a later 0.x release" in run.stderr
    assert not (app.home / "bin" / "restic").exists()


# --- greycat.sh -------------------------------------------------------------------------------------------------------

@pytest.fixture
def built(app):
    run = app.run("build.sh", **build_env())
    assert run.returncode == 0, run.stderr
    (app.home / "store").mkdir()
    return {**build_env(), **ACCOUNTS, "FAKE_MOUNTS": str(app.home / "store")}


def test_greycat_start_hands_over_to_the_launcher_on_the_mounted_store(app, built):
    run = app.run("greycat.sh", **built, PROGRAM_START_CHECK="sensors::ready", PROGRAM_ADMIN_ROLE="reader",
                  PROGRAM_AUTHENTICATION="reader:test-read-token")
    assert run.returncode == 0, run.stderr
    # The launcher keeps everything in GC_STORE_DIR, the mount of the FS Bucket: the store itself in gcdata/.
    assert run.stdout.strip() == (f"launcher in server GC_STORE_DIR={app.home / 'store'}"
                                  " accounts=sensor:sensor:GC_SENSOR_PASSWORD reader:reader:GC_READER_PASSWORD"
                                  " dashboard:reader:GC_DASHBOARD_PASSWORD"
                                  " admin=reader check=sensors::ready backups=1 auth=unset")


@pytest.mark.parametrize("password, account", [("GC_DASHBOARD_PASSWORD", "dashboard"), ("GC_SENSOR_PASSWORD", "sensor")])
def test_greycat_start_refuses_an_account_without_password(app, built, password, account):
    run = app.run("greycat.sh", **{**built, password: ""})
    assert run.returncode == 1 and f"{password} is not set: the account {account}" in run.stderr
    assert "launcher" not in run.stdout


def test_greycat_start_refuses_an_unmounted_store(app, built):
    run = app.run("greycat.sh", **{**built, "FAKE_MOUNTS": ""})
    assert run.returncode == 1 and "FS Bucket is not mounted" in run.stderr
    assert "launcher" not in run.stdout


def test_greycat_start_refuses_a_second_instance(app, built):
    run = app.run("greycat.sh", **built, INSTANCE_NUMBER="1")
    assert run.returncode == 1 and "one instance only" in run.stderr


def test_greycat_start_refuses_a_store_set_elsewhere(app, built):
    run = app.run("greycat.sh", **built, GC_STORE_DIR="/tmp/elsewhere")
    assert run.returncode == 1 and "GC_STORE_DIR is set" in run.stderr


def test_greycat_start_refuses_a_program_at_another_commit(app, program):
    env = build_env(PROGRAM_REPOSITORY=program[0], PROGRAM_COMMIT=program[1], PROGRAM_FOLDER="server")
    assert app.run("build.sh", **env).returncode == 0
    (app.home / "store").mkdir()
    run = app.run("greycat.sh", **{**env, **ACCOUNTS, "FAKE_MOUNTS": str(app.home / "store"),
                                   "PROGRAM_COMMIT": "3" * 40})
    assert run.returncode == 1 and "program/ is at" in run.stderr


def test_greycat_start_refuses_another_role(app, built):
    run = app.run("greycat.sh", **{**built, "SCENARIO_ROLE": "backup"})
    assert run.returncode == 1 and "greycat application only" in run.stderr


def test_greycat_start_without_build_refused(app):
    (app.home / "store").mkdir()
    run = app.run("greycat.sh", **build_env(), FAKE_MOUNTS=str(app.home / "store"))
    assert run.returncode == 1 and "the build did not assemble the server folder" in run.stderr


# --- backups, GreyCat half --------------------------------------------------------------------------------------------

@pytest.fixture
def archiving(app, built):
    write(app.home / "server" / "bin" / "greycat", FAKE_GREYCAT, True)
    archives = app.home / "store" / "backups"
    archives.mkdir()
    return {**built, "BACKUP_INTERVAL_HOURS": "6"}, archives


def test_archive_made_with_its_checksum(app, archiving):
    env, archives = archiving
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 0, run.stderr
    (archive,) = archives.glob("*.gcbkp")
    assert (archives / f"{archive.name}.sha256").read_text() == hashlib.sha256(archive.read_bytes()).hexdigest() + "\n"
    assert any("--url=http://127.0.0.1:8080 runtime::Runtime::backup_full" in c for c in app.calls())


def test_the_new_archive_is_found_whatever_its_date(app, archiving):
    # The new archive is not found by a marker written before the call: on a volume whose dates are coarser than the
    # call, or behind, it would read as old, and the round would find no new archive.
    env, archives = archiving
    write(archives / "kept.gcbkp", "kept")
    run = app.run("backup-archive.sh", **env, FAKE_GREYCAT_MTIME="200001010000")
    assert run.returncode == 0, run.stderr
    (new,) = [a for a in archives.glob("*.gcbkp") if a.name != "kept.gcbkp"]
    assert (archives / f"{new.name}.sha256").is_file() and not (archives / "kept.gcbkp.sha256").exists()


def test_archive_waits_quietly_for_the_first_start_of_greycat(app, archiving):
    # Backups on before GreyCat has ever started: no folder of archives yet, and nothing wrong.
    env, archives = archiving
    archives.rmdir()
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 0, run.stderr
    assert "GreyCat has not started on this store, no archive this round" in run.stdout
    assert not any("backup_full" in c for c in app.calls())


def test_archive_stops_when_the_folder_of_archives_is_gone_after_the_first_start(app, archiving):
    # store/initialised: GreyCat has started on this store, and the launcher has made backups/. Its absence is a fault,
    # which a quiet round every 10 minutes would hide.
    env, archives = archiving
    archives.rmdir()
    write(app.home / "store" / "initialised", "")
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 1 and "is missing, although GreyCat has started on this store" in run.stderr
    assert not any("backup_full" in c for c in app.calls())


def test_no_archive_while_the_last_complete_one_is_recent(app, archiving):
    env, archives = archiving
    assert app.run("backup-archive.sh", **env).returncode == 0
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 0 and len(list(archives.glob("*.gcbkp"))) == 1
    # Never a code 0 without a line.
    assert "is younger than 6 hours: no archive this round" in run.stdout


def test_an_archive_dated_ahead_of_the_clock_stops_the_archive_half(app, archiving):
    # Dated ahead of the clock, it would read as younger than the interval until that date: the round would end in 0,
    # without a line, and no archive would be made.
    env, archives = archiving
    write(archives / "ahead.gcbkp", "ahead")
    write(archives / "ahead.gcbkp.sha256", hashlib.sha256(b"ahead").hexdigest() + "\n")
    ahead = time.time() + 2 * 3600
    os.utime(archives / "ahead.gcbkp", (ahead, ahead))
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 1 and "ahead.gcbkp is dated" in run.stderr
    assert "Correct the clock, then remove ahead.gcbkp and ahead.gcbkp.sha256 from store/backups/" in run.stderr
    assert not any("backup_full" in c for c in app.calls())


def test_an_old_archive_is_followed_by_a_new_one(app, archiving):
    env, archives = archiving
    write(archives / "old.gcbkp", "old")
    write(archives / "old.gcbkp.sha256", hashlib.sha256(b"old").hexdigest() + "\n")
    old = time.time() - 7 * 3600
    os.utime(archives / "old.gcbkp", (old, old))
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 0, run.stderr
    assert len(list(archives.glob("*.gcbkp.sha256"))) == 2


def test_failed_backup_full_fails_without_checksum(app, archiving):
    env, archives = archiving
    run = app.run("backup-archive.sh", **env, FAKE_GREYCAT_FAIL="1")
    assert run.returncode == 1 and "backup_full failed" in run.stderr
    assert list(archives.glob("*.sha256")) == []


def test_backup_full_lasts_one_interval_at_most(app, archiving):
    # timeout replaced: it writes its arguments, then answers as a deadline that has passed (124), without waiting.
    env, archives = archiving
    write(app.bin / "timeout", '#!/usr/bin/env bash\necho "timeout $*" >> "$FAKE_LOG"\nexit 124\n', True)
    run = app.run("backup-archive.sh", **env)
    assert run.returncode == 1 and "backup_full did not finish in 21600 s" in run.stderr, run.stderr
    assert any(c.startswith("timeout 21600 env ") and c.endswith("runtime::Runtime::backup_full") for c in app.calls())
    assert list(archives.glob("*.sha256")) == []


def test_orphan_checksums_are_removed(app, archiving):
    env, archives = archiving
    write(archives / "gone.gcbkp.sha256", "0" * 64)
    app.run("backup-archive.sh", **env, FAKE_GREYCAT_FAIL="1")
    assert not (archives / "gone.gcbkp.sha256").exists()


def test_archive_refuses_an_unmounted_store(app, archiving):
    env, _ = archiving
    run = app.run("backup-archive.sh", **{**env, "FAKE_MOUNTS": ""})
    assert run.returncode == 1 and "not mounted" in run.stderr


@pytest.mark.parametrize("interval", ["0", "x", "", "06"])
def test_archive_refuses_a_bad_interval(app, archiving, interval):
    env, _ = archiving
    run = app.run("backup-archive.sh", **{**env, "BACKUP_INTERVAL_HOURS": interval})
    assert run.returncode == 1 and "BACKUP_INTERVAL_HOURS" in run.stderr


def test_cron_does_nothing_on_greycat_without_backups(app, archiving):
    env, archives = archiving
    env = {k: v for k, v in env.items() if k != "BACKUP_INTERVAL_HOURS"}
    run = app.run("cron.sh", **env)
    assert run.returncode == 0 and list(archives.iterdir()) == []


def test_cron_archives_on_greycat_with_backups(app, archiving):
    env, archives = archiving
    write(app.bin / "mounts", env["FAKE_MOUNTS"])
    run = app.run("cron.sh", **env)
    assert run.returncode == 0, run.stderr
    assert len(list(archives.glob("*.gcbkp.sha256"))) == 1


SECRETS = {**ACCOUNTS, "GC_ADMIN_PASSWORD": "test-admin-password", "PROGRAM_AUTHENTICATION": "reader:test-read-token"}


def seen_by(app, script, **env):
    """The environment that cron.sh gives to script, replaced by a script that writes its environment."""
    write(app.home / "clevercloud" / script, '#!/usr/bin/env bash\nenv > "$(dirname "$0")/../seen.env"\n', True)
    run = app.run("cron.sh", **env)
    assert run.returncode == 0, run.stderr
    return dict(line.split("=", 1) for line in (app.home / "seen.env").read_text().splitlines() if "=" in line)


def test_cron_gives_the_greycat_half_no_password(app):
    seen = seen_by(app, "backup-archive.sh", SCENARIO_ROLE="greycat", BACKUP_INTERVAL_HOURS="6", **SECRETS)
    assert not set(SECRETS) & set(seen)
    assert not any(secret in value for secret in SECRETS.values() for value in seen.values())
    assert seen["SCENARIO_ROLE"] == "greycat" and seen["BACKUP_INTERVAL_HOURS"] == "6" and "PATH" in seen


def test_cron_gives_the_backup_half_its_settings_only(app, sending):
    env, _, _ = sending
    seen = seen_by(app, "backup-send.sh", **env, **SECRETS)
    assert not set(SECRETS) & set(seen)
    assert seen["RESTIC_PASSWORD"] == env["RESTIC_PASSWORD"] and seen["BACKUP_MAX_AGE_HOURS"] == "18"
    assert seen["BACKUP_DESTINATION"] == "cellar" and seen["BACKUP_COMPRESSION"] == "auto"
    assert seen["CELLAR_ADDON_KEY_SECRET"] == "test-key-secret"
    assert "FAKE_RESTIC_STATE" not in seen


def test_cron_gives_the_backup_half_the_keys_of_an_s3_bucket(app, sending):
    env, _, _ = sending
    seen = seen_by(app, "backup-send.sh", **s3_destination(env), **SECRETS)
    assert not set(SECRETS) & set(seen)
    assert seen["BACKUP_DESTINATION"] == "s3" and seen["BACKUP_S3_REGION"] == "eu-west-1"
    assert seen["BACKUP_S3_KEY_ID"] == "test-s3-key-id" and seen["BACKUP_S3_KEY_SECRET"] == "test-s3-key-secret"


def test_cron_puts_no_secret_on_the_command_line_of_any_process(app, sending):
    # env -i given every kept value, the restic password and the S3 keys included, as its arguments would let any
    # process of the instance read them in ps or /proc/<pid>/cmdline. A fake env, first in the PATH of the login shell
    # (~/.bash_profile runs after the PATH of the system), records the arguments of every call; the half records its
    # own.
    env, _, _ = sending
    calls = app.tmp / "arguments.log"
    write(app.bin / "env", f'#!/bin/sh\nprintf "env %s\\n" "$*" >> "{calls}"\nexec /usr/bin/env "$@"\n', True)
    write(app.tmp / ".bash_profile", f'export PATH="{app.bin}:$PATH"\n')
    write(app.home / "clevercloud" / "backup-send.sh",
          f'#!/bin/bash\nprintf "half %s %s\\n" "$0" "$*" >> "{calls}"\nenv > "$(dirname "$0")/../seen.env"\n', True)
    secrets = {**SECRETS, "RESTIC_PASSWORD": "test-restic-password", "BACKUP_S3_KEY_ID": "test-s3-key-id",
               "BACKUP_S3_KEY_SECRET": "test-s3-key-secret"}
    run = app.run("cron.sh", **s3_destination(env), **SECRETS)
    assert run.returncode == 0, run.stderr
    recorded = calls.read_text()
    assert "half " in recorded and "env " in recorded  # the half ran, and the fake env is reached from this shell
    assert not any(value in recorded for value in secrets.values())
    seen = (app.home / "seen.env").read_text()
    assert "RESTIC_PASSWORD=test-restic-password" in seen and "BACKUP_S3_KEY_SECRET=test-s3-key-secret" in seen
    assert not any(value in seen for value in SECRETS.values())


def test_cron_gives_the_half_the_kept_settings_alone_and_intact(app, sending):
    # Removing variables one by one in the shell would let through a name that bash cannot hold (my.dotted), and one
    # named like a local variable of the script (run_name); one named like another (run_script) would stop the round.
    # The half starts from an empty environment.
    env, _, _ = sending
    tricky = 'a value with  spaces, "double" and \'single\' quotes, $HOME, a \\ and\na second line'
    write(app.home / "clevercloud" / "backup-send.sh",
          '#!/bin/bash\ncd "$(dirname "$0")/.."\nenv -0 > seen.env\nprintf "%s" "$RESTIC_PASSWORD" > password.txt\n', True)
    strays = {"my.dotted": "test-stray-dotted", "run_name": "test-stray-run-name", "run_script": "test-stray-script",
              "run_kept": "test-stray-kept", "BASH_FUNC_leak%%": "() { echo test-stray-function; }",
              "GC_ADMIN_PASSWORD": "test-admin-password"}
    run = app.run("cron.sh", **{**env, "RESTIC_PASSWORD": tricky}, **strays)
    assert run.returncode == 0, run.stderr
    assert (app.home / "password.txt").read_text() == tricky
    seen = dict(entry.split("=", 1) for entry in (app.home / "seen.env").read_text().split("\0") if entry)
    assert not any("test-stray" in value or "test-admin" in value for value in seen.values())
    kept = {"PATH", "HOME", "SCENARIO_ROLE", "SCENARIO_NAME", "RESTIC_REPOSITORY", "RESTIC_PASSWORD",
            "BACKUP_DESTINATION", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET", "BACKUP_COMPRESSION",
            "BACKUP_KEEP_DAILY", "BACKUP_KEEP_WEEKLY", "BACKUP_KEEP_MONTHLY", "BACKUP_CHECK_INTERVAL_HOURS",
            "BACKUP_MAX_AGE_HOURS", "BACKUP_SEND_TIMEOUT_HOURS"}
    # bash sets PWD, SHLVL, OLDPWD and _ of its own
    assert set(seen) - {"PWD", "SHLVL", "OLDPWD", "_"} == kept
    given = {**app.env, **env}
    assert {k: seen[k] for k in kept - {"RESTIC_PASSWORD", "PATH"}} == {
        k: given[k] for k in kept - {"RESTIC_PASSWORD", "PATH"}}


@pytest.mark.parametrize("role", ["", "automate"])
def test_cron_does_nothing_on_another_application_of_the_repository(app, role):
    # Every application of this repository reads clevercloud/cron.json, those of extensions/sparql included.
    run = app.run("cron.sh", SCENARIO_ROLE=role)
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")


# --- backups, backup half ---------------------------------------------------------------------------------------------

@pytest.fixture
def sending(app, tmp_path):
    write(app.home / "bin" / "restic", FAKE_RESTIC, True)
    store = app.home / "store"
    archives = store / "backups"
    archives.mkdir(parents=True)
    state = tmp_path / "restic.json"
    state.write_text("[]")
    env = {"SCENARIO_ROLE": "backup", "FAKE_MOUNTS": str(store), "FAKE_RESTIC_STATE": str(state),
           "RESTIC_REPOSITORY": "s3:https://cellar.example.test/b/restic", "RESTIC_PASSWORD": "test-restic-password",
           "BACKUP_DESTINATION": "cellar", "CELLAR_ADDON_KEY_ID": "test-key-id",
           "CELLAR_ADDON_KEY_SECRET": "test-key-secret", "BACKUP_COMPRESSION": "auto", "BACKUP_KEEP_DAILY": "7",
           "BACKUP_KEEP_WEEKLY": "4", "BACKUP_KEEP_MONTHLY": "6",
           "BACKUP_CHECK_INTERVAL_HOURS": "24", "BACKUP_MAX_AGE_HOURS": "18", "BACKUP_SEND_TIMEOUT_HOURS": "6"}
    return env, archives, state


def s3_destination(env):
    """env of sending, its restic repository in an S3 bucket of the installation instead of the Cellar add-on."""
    changed = {k: v for k, v in env.items() if not k.startswith("CELLAR_ADDON_")}
    return {**changed, "BACKUP_DESTINATION": "s3", "RESTIC_REPOSITORY": "s3:https://s3.example.test/greycat-backups",
            "BACKUP_S3_KEY_ID": "test-s3-key-id", "BACKUP_S3_KEY_SECRET": "test-s3-key-secret",
            "BACKUP_S3_REGION": "eu-west-1"}


def archive(archives, name, content, checksum=None, age=0.0):
    """A complete archive and its checksum file, modified age seconds ago."""
    write(archives / name, content)
    write(archives / f"{name}.sha256", (checksum or hashlib.sha256(content.encode()).hexdigest()) + "\n")
    moment = time.time() - age
    os.utime(archives / name, (moment, moment))


def sent_archives(state):
    return [tag for s in json.loads(state.read_text()) for tag in s["tags"] if tag.startswith("archive:")]


def test_round_sends_complete_archives_once_then_forgets_and_checks(app, sending):
    env, archives, state = sending
    archive(archives, "one.gcbkp", "first")
    write(archives / "partial.gcbkp", "no checksum yet")
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 0, run.stderr
    (snapshot,) = json.loads(state.read_text())
    assert snapshot["tags"] == ["greycat-backup", "archive:one.gcbkp", "sha256:" + hashlib.sha256(b"first").hexdigest()]
    assert snapshot["sha256"] == hashlib.sha256(b"first").hexdigest() and snapshot["hostname"] == "greycat"
    calls = app.calls()
    assert any(c.startswith("restic forget") and "--keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune" in c
               for c in calls)
    assert any(c.startswith("restic check") and "--read-data-subset=5%" in c for c in calls)
    assert "last snapshot 0 hours ago" in run.stdout
    again = app.run("backup-send.sh", **env)
    assert again.returncode == 0 and len(json.loads(state.read_text())) == 1
    assert sum(c.startswith("restic check") for c in app.calls()) == 1


def test_a_newer_archive_is_sent_once_its_round_comes(app, sending):
    # Two --tag options (greycat-backup, archive:<name>) are read by restic as alternatives: from the first snapshot
    # on, every later archive would read as already sent. The round asks for both tags in one option.
    env, archives, state = sending
    archive(archives, "one.gcbkp", "first", age=20)
    assert app.run("backup-send.sh", **env).returncode == 0
    archive(archives, "two.gcbkp", "second", age=10)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 0, run.stderr
    assert "backup: two.gcbkp sent" in run.stdout and "sending one.gcbkp" not in run.stdout
    assert any(c.startswith("restic snapshots") and "--tag greycat-backup,archive:two.gcbkp" in c for c in app.calls())


@pytest.mark.parametrize("count", [2, 3])
def test_archives_of_one_day_send_the_most_recent_once_and_never_again(app, sending, count):
    # The retention keeps the most recent snapshot of each day: of two snapshots of one day it removes one, which the
    # next round would send again, without end (measured with restic 0.20.0). Only the most recent archive goes, with
    # its own date.
    env, archives, state = sending
    for n in range(count):
        archive(archives, f"a{n}.gcbkp", f"archive {n}", age=10 * (count - n))  # a<count-1> is the most recent
    newest = f"a{count - 1}.gcbkp"
    for _ in range(3):
        run = app.run("backup-send.sh", **env)
        assert run.returncode == 0, run.stderr
    assert sum(c.startswith("restic backup ") for c in app.calls()) == 1
    assert sent_archives(state) == [f"archive:{newest}"]
    (snapshot,) = json.loads(state.read_text())
    moment = datetime.datetime.fromtimestamp((archives / newest).stat().st_mtime, datetime.timezone.utc)
    assert snapshot["time"] == moment.replace(microsecond=0).isoformat()


def test_a_more_recent_archive_of_the_next_day_is_sent(app, sending):
    env, archives, state = sending
    env = {**env, "BACKUP_MAX_AGE_HOURS": "48"}
    archive(archives, "monday-1.gcbkp", "monday 1", age=24 * 3600 + 20)
    archive(archives, "monday-2.gcbkp", "monday 2", age=24 * 3600 + 10)
    for _ in range(2):
        assert app.run("backup-send.sh", **env).returncode == 0
    archive(archives, "tuesday.gcbkp", "tuesday", age=0)
    for _ in range(2):
        assert app.run("backup-send.sh", **env).returncode == 0
    assert sorted(sent_archives(state)) == ["archive:monday-2.gcbkp", "archive:tuesday.gcbkp"]
    assert sum(c.startswith("restic backup ") for c in app.calls()) == 2


def test_the_fake_restic_keeps_the_most_recent_snapshot_of_each_day(app, sending, tmp_path):
    # forget --keep-daily N, as restic 0.20.0 applies it: one snapshot per day, the most recent, for the N most recent
    # days; --latest 1 lists the most recent by date, not the last one written.
    env, _, state = sending
    def at(day, hour):
        return {"time": f"2026-11-{day:02d}T{hour:02d}:00:00+00:00", "hostname": "greycat", "tags": ["greycat-backup"],
                "id": f"{day}-{hour}", "sha256": "", "content": ""}
    state.write_text(json.dumps([at(2, 9), at(1, 10), at(2, 18), at(1, 16), at(3, 8)]))
    run = app.run("restic.sh", "forget", "--host", "greycat", "--tag", "greycat-backup", "--group-by", "host",
                  "--keep-daily", "2", "--keep-weekly", "0", "--keep-monthly", "0", **env)
    assert run.returncode == 0, run.stderr
    assert sorted(s["id"] for s in json.loads(state.read_text())) == ["2-18", "3-8"]
    run = app.run("restic.sh", "snapshots", "--json", "--host", "greycat", "--latest", "1", **env)
    assert [s["id"] for s in json.loads(run.stdout)] == ["3-8"]
    # Fewer days than --keep-daily: the oldest snapshot stays as well, as restic 0.20.0 keeps it.
    state.write_text(json.dumps([at(4, 10), at(4, 16)]))
    run = app.run("restic.sh", "forget", "--host", "greycat", "--tag", "greycat-backup", "--group-by", "host",
                  "--keep-daily", "7", "--keep-weekly", "0", "--keep-monthly", "0", **env)
    assert run.returncode == 0, run.stderr
    assert sorted(s["id"] for s in json.loads(state.read_text())) == ["4-10", "4-16"]


def test_an_archive_older_than_the_last_snapshot_is_not_sent(app, sending):
    # The most recent archive gone from the FS Bucket, or a clock gone back: the archive left is older than the last
    # snapshot of the same day. Sent, the retention would remove it, and every round would send it again.
    env, archives, state = sending
    newer = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10)
    state.write_text(json.dumps([{"time": newer.replace(microsecond=0).isoformat(), "hostname": "greycat",
                                  "tags": ["greycat-backup", "archive:gone.gcbkp"], "id": "gone", "sha256": "",
                                  "content": ""}]))
    archive(archives, "older.gcbkp", "older", age=60)
    for _ in range(3):
        run = app.run("backup-send.sh", **env)
        assert run.returncode == 0, run.stderr
        assert "older.gcbkp, of " in run.stdout
        assert "not sent: it is not more recent than the last snapshot of this installation" in run.stdout
    assert not any(c.startswith("restic backup ") for c in app.calls())
    assert sent_archives(state) == ["archive:gone.gcbkp"]


def test_an_archive_dated_ahead_of_the_clock_stops_the_round(app, sending):
    # A snapshot from the future would keep the age alert silent until that date, and every archive after it, older
    # than that snapshot, would never be sent.
    env, archives, state = sending
    archive(archives, "ahead.gcbkp", "ahead", age=-600)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 1 and "more than 5 minutes ahead of the clock of this application" in run.stderr
    # The round says what to do.
    assert "Correct the clock of the GreyCat application, then remove ahead.gcbkp and ahead.gcbkp.sha256" in run.stderr
    assert json.loads(state.read_text()) == []
    assert not any(c.startswith("restic backup ") for c in app.calls())


def test_a_last_snapshot_dated_ahead_of_the_clock_raises_an_alert(app, sending):
    # A snapshot dated ahead of the clock (the clock has gone back since): the age alert would stay silent until its
    # date, and every archive, older than it, would stay unsent.
    env, archives, state = sending
    ahead = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)
    state.write_text(json.dumps([{"time": ahead.replace(microsecond=0).isoformat(), "hostname": "greycat",
                                  "tags": ["greycat-backup", "archive:ahead.gcbkp"], "id": "aheadid1", "sha256": "",
                                  "content": ""}]))
    archive(archives, "now.gcbkp", "now")
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 3 and "ALERT backup in the future: the last snapshot, aheadid1" in run.stderr
    assert "clevercloud/restic.sh forget --prune aheadid1" in run.stderr
    assert not any(c.startswith("restic backup ") for c in app.calls())


def test_an_archive_a_few_seconds_ahead_of_the_clock_is_sent(app, sending):
    # Within the 5 minutes of tolerance, the most common case in service: sent, without an alert.
    env, archives, state = sending
    archive(archives, "soon.gcbkp", "soon", age=-10)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 0, run.stderr
    assert "backup: soon.gcbkp sent" in run.stdout and "ALERT" not in run.stdout + run.stderr
    assert sent_archives(state) == ["archive:soon.gcbkp"]


def test_an_archive_of_the_same_second_as_the_last_snapshot_is_not_sent(app, sending):
    # Not more recent than the last snapshot: the rule that keeps an archive the retention would remove from being sent
    # again at every round. Two snapshots of one second would both stay in a small repository, where restic keeps the
    # oldest snapshot too: the rule still holds, as nothing new is sent.
    env, archives, state = sending
    archive(archives, "same.gcbkp", "same", age=60)
    moment = datetime.datetime.fromtimestamp(int((archives / "same.gcbkp").stat().st_mtime), datetime.timezone.utc)
    state.write_text(json.dumps([{"time": moment.isoformat(), "hostname": "greycat",
                                  "tags": ["greycat-backup", "archive:other.gcbkp"], "id": "other", "sha256": "",
                                  "content": ""}]))
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 0, run.stderr
    assert "same.gcbkp, of " in run.stdout and "not sent" in run.stdout
    assert not any(c.startswith("restic backup ") for c in app.calls())


def test_the_fake_restic_reads_tags_as_restic_does(app, sending):
    # restic 0.20.0: one --tag a,b requires both tags; two --tag options are alternatives.
    env, archives, state = sending
    archive(archives, "one.gcbkp", "first")
    assert app.run("backup-send.sh", **env).returncode == 0

    def listed(*tags):
        args = [a for t in tags for a in ("--tag", t)]
        run = app.run("restic.sh", "snapshots", "--json", "--host", "greycat", *args, **env)
        assert run.returncode == 0, run.stderr
        return len(json.loads(run.stdout))
    assert listed("greycat-backup", "archive:two.gcbkp") == 1
    assert listed("greycat-backup,archive:two.gcbkp") == 0
    assert listed("greycat-backup,archive:one.gcbkp") == 1


@pytest.mark.parametrize("command, message", [
    ("stat", "neither stat -c %Y (GNU) nor stat -f %m (BSD) gives it"),
    ("date", "neither date -d @seconds (GNU) nor date -r seconds (BSD) writes it"),
])
def test_round_stops_when_the_date_of_the_archive_cannot_be_read(app, sending, command, message):
    # stat and date, GNU or BSD: no other tool for a date. A command that fails in both forms stops the round.
    env, archives, state = sending
    archive(archives, "one.gcbkp", "first")
    write(app.bin / command, "#!/bin/sh\nexit 1\n", True)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 1 and message in run.stderr, run.stderr
    assert json.loads(state.read_text()) == []
    assert not any(c.startswith("restic backup ") for c in app.calls())


def test_round_refuses_an_archive_that_does_not_match_its_checksum(app, sending):
    env, archives, state = sending
    archive(archives, "bad.gcbkp", "content", checksum="0" * 64)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 1 and "does not match its checksum" in run.stderr
    assert json.loads(state.read_text()) == []


def test_round_alerts_when_the_last_snapshot_is_too_old(app, sending):
    env, archives, _ = sending
    # The snapshot takes the date of its archive: an archive of 20 hours ago gives a snapshot of 20 hours ago.
    archive(archives, "one.gcbkp", "first", age=20 * 3600 + 60)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 3 and "ALERT backup too old: last snapshot 20 hours ago" in run.stderr


def test_round_alerts_without_any_snapshot(app, sending):
    env, _, _ = sending
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 3 and "ALERT backup too old: no snapshot yet" in run.stderr


def test_round_stops_when_the_snapshots_cannot_be_read(app, sending):
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    run = app.run("backup-send.sh", **env, FAKE_RESTIC_SNAPSHOTS_CODE="1")
    assert run.returncode != 0
    assert not any(c.startswith(("restic backup", "restic forget")) for c in app.calls())


def test_round_stops_at_a_failed_forget(app, sending):
    env, _, _ = sending
    run = app.run("backup-send.sh", **env, FAKE_RESTIC_FORGET_CODE="1")
    assert run.returncode == 1
    assert not any(c.startswith("restic check") for c in app.calls())


def test_round_gives_restic_the_cellar_keys_only_through_its_environment(app, sending):
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    assert app.run("backup-send.sh", **env).returncode == 0
    assert not any("test-key" in c or "test-restic-password" in c for c in app.calls())


@pytest.mark.parametrize("name", ["RESTIC_PASSWORD", "CELLAR_ADDON_KEY_ID", "BACKUP_KEEP_DAILY", "BACKUP_MAX_AGE_HOURS",
                                  "BACKUP_COMPRESSION", "BACKUP_DESTINATION", "BACKUP_SEND_TIMEOUT_HOURS"])
def test_round_refuses_a_missing_setting(app, sending, name):
    env, _, _ = sending
    run = app.run("backup-send.sh", **{k: v for k, v in env.items() if k != name})
    assert run.returncode == 1 and name in run.stderr
    assert not any(c.startswith("restic backup") for c in app.calls())


@pytest.mark.parametrize("hours", ["0", "6.5", "six", ""])
def test_round_refuses_a_send_bound_that_is_absent_or_not_a_whole_number(app, sending, hours):
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    run = app.run("backup-send.sh", **{**env, "BACKUP_SEND_TIMEOUT_HOURS": hours})
    assert run.returncode == 1 and "BACKUP_SEND_TIMEOUT_HOURS" in run.stderr and "above 0" in run.stderr
    assert not any(c.startswith("restic backup") for c in app.calls())


def test_the_scripts_leave_the_ranges_of_the_backup_to_the_plan():
    """The plan alone declares the ranges of the backup settings, and the scripts check only that a value is there,
    and a whole number."""
    scripts = "\n".join(path.read_text() for path in sorted((ROOT / "clevercloud").glob("*.sh")))
    for bound in ("8760", "168", "1000"):
        assert bound not in scripts, bound
    # Nor the other validations of the plan: the values of compression, the retention that keeps nothing, the form
    # of name. The scripts check that each value is set.
    for rule in ("auto|max|off", "BACKUP_KEEP_DAILY + ", "{1,20}"):
        assert rule not in scripts, rule


# The fixed values of clevercloud/common.sh, as they stand: a change is made here too, on purpose.
CONSTANTS = {"PLATFORM_PORT": "8080", "CLOCK_AHEAD_SECONDS": "300", "OPEN_SECONDS": "120", "LISTING_SECONDS": "300",
             "RETENTION_SECONDS": "3600", "CHECK_SECONDS": "3600", "CHECK_SUBSET": '"5%"'}


def test_the_named_constants_hold_their_values():
    text = (ROOT / "clevercloud" / "common.sh").read_text()
    assert dict(re.findall(r"^  ([A-Z_]+)=(\S+)", text, re.MULTILINE)) == CONSTANTS


def test_each_restic_command_of_a_round_is_bounded_by_its_named_constant(app, sending):
    # A constant swapped with another, such as a listing bounded by OPEN_SECONDS, fails here.
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    recording_timeout(app)
    run = app.run("backup-send.sh", **env)
    assert run.returncode == 0, run.stderr
    # One pair per call, so that a first listing bounded otherwise is seen, not only the last one.
    calls = [(c.split()[3], c.split()[1]) for c in app.calls() if c.startswith("timeout ") and " bin/restic " in c]
    expected = {"snapshots": "300", "backup": "21600", "forget": "3600", "check": "3600"}
    assert {command for command, _ in calls} == set(expected), app.calls()
    assert [(command, bound) for command, bound in calls if bound != expected[command]] == [], app.calls()
    assert len([command for command, _ in calls if command == "snapshots"]) >= 2, app.calls()
    assert any(c.startswith("timeout 3600 bin/restic check --quiet --read-data-subset=5%") for c in app.calls())
    # forget and check have the same bound, 3600: the run above cannot tell them apart, so each line names its own.
    lines = (ROOT / "clevercloud" / "backup-send.sh").read_text().splitlines()
    assert [line for line in lines if " forget " in line and "restic_within" in line] == [
        line for line in lines if '"$RETENTION_SECONDS" forget ' in line]
    assert [line for line in lines if " check " in line and "restic_within" in line] == [
        line for line in lines if '"$CHECK_SECONDS" check ' in line]
    assert len([line for line in lines if '"$RETENTION_SECONDS" forget ' in line]) == 1
    assert len([line for line in lines if '"$CHECK_SECONDS" check ' in line]) == 1


def recording_timeout(app):
    """timeout replaced by a wrapper that writes its arguments, then runs the command without a bound."""
    write(app.bin / "timeout", '#!/usr/bin/env bash\necho "timeout $*" >> "$FAKE_LOG"\n'
                               'while [ "${1#-}" != "$1" ]; do shift; done\nshift\nexec "$@"\n', True)


def test_the_send_is_bounded_by_send_timeout_hours(app, sending):
    # The bound is a setting, not written in the script: an archive that takes longer to send than a fixed bound
    # would fail at every round.
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    recording_timeout(app)
    run = app.run("backup-send.sh", **{**env, "BACKUP_SEND_TIMEOUT_HOURS": "9"})
    assert run.returncode == 0, run.stderr
    assert any(c.startswith("timeout 32400 bin/restic backup ") for c in app.calls()), app.calls()


def test_restic_for_the_operator_is_bounded_by_send_timeout_hours(app, sending):
    env, _, _ = sending
    recording_timeout(app)
    run = app.run("restic.sh", "snapshots", **{**env, "BACKUP_SEND_TIMEOUT_HOURS": "2"})
    assert run.returncode == 0, run.stderr
    assert "timeout --foreground 7200 bin/restic snapshots" in app.calls()


@pytest.mark.parametrize("script", ["restic.sh", "backup.sh"])
def test_the_operator_and_the_start_refuse_a_missing_send_bound(app, sending, script):
    env, _, _ = sending
    run = app.run(script, *(["snapshots"] if script == "restic.sh" else []),
                  **{k: v for k, v in env.items() if k != "BACKUP_SEND_TIMEOUT_HOURS"})
    assert run.returncode == 1 and "BACKUP_SEND_TIMEOUT_HOURS" in run.stderr
    assert not any(c.startswith("restic ") for c in app.calls())


@pytest.mark.parametrize("compression", ["auto", "max", "off"])
def test_round_compresses_as_the_module_says(app, sending, compression, tmp_path):
    # RESTIC_COMPRESSION is the default of --compression for every restic command: backup, and the repack of forget
    # --prune, read it alike (restic 0.20.0).
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    seen = tmp_path / "seen.json"
    run = app.run("backup-send.sh", **{**env, "BACKUP_COMPRESSION": compression}, FAKE_RESTIC_SEEN=str(seen))
    assert run.returncode == 0, run.stderr
    assert json.loads(seen.read_text())["RESTIC_COMPRESSION"] == compression
    calls = app.calls()
    assert any(c.startswith("restic backup ") for c in calls) and any(c.startswith("restic forget ") for c in calls)


def test_round_refuses_an_empty_compression(app, sending):
    # The values of backup.compression are declared once, in the plan: the round checks only that one is set.
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    run = app.run("backup-send.sh", **{**env, "BACKUP_COMPRESSION": ""})
    assert run.returncode == 1 and "BACKUP_COMPRESSION is not set" in run.stderr
    assert not any(c.startswith("restic") for c in app.calls())


def test_round_gives_restic_the_cellar_keys_for_the_cellar_add_on(app, sending, tmp_path):
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    seen = tmp_path / "seen.json"
    stray = {"BACKUP_S3_KEY_ID": "test-stray-key-id", "BACKUP_S3_KEY_SECRET": "test-stray-key-secret"}
    assert app.run("backup-send.sh", **env, **stray, FAKE_RESTIC_SEEN=str(seen)).returncode == 0
    assert json.loads(seen.read_text()) == {"AWS_ACCESS_KEY_ID": "test-key-id", "AWS_SECRET_ACCESS_KEY": "test-key-secret",
                                            "AWS_DEFAULT_REGION": None, "RESTIC_COMPRESSION": "auto"}


def test_round_sends_to_an_s3_bucket_with_its_own_keys_and_never_shows_them(app, sending, tmp_path):
    env, archives, state = sending
    archive(archives, "one.gcbkp", "first")
    seen = tmp_path / "seen.json"
    run = app.run("backup-send.sh", **s3_destination(env), FAKE_RESTIC_SEEN=str(seen))
    assert run.returncode == 0, run.stderr
    assert len(json.loads(state.read_text())) == 1
    assert json.loads(seen.read_text()) == {"AWS_ACCESS_KEY_ID": "test-s3-key-id",
                                            "AWS_SECRET_ACCESS_KEY": "test-s3-key-secret",
                                            "AWS_DEFAULT_REGION": "eu-west-1", "RESTIC_COMPRESSION": "auto"}
    shown = run.stdout + run.stderr + "\n".join(app.calls())
    assert not any(secret in shown for secret in ("test-s3-key", "test-restic-password"))


def test_round_to_an_s3_bucket_without_region_sets_none(app, sending, tmp_path):
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    seen = tmp_path / "seen.json"
    s3 = {k: v for k, v in s3_destination(env).items() if k != "BACKUP_S3_REGION"}
    assert app.run("backup-send.sh", **s3, FAKE_RESTIC_SEEN=str(seen)).returncode == 0
    assert json.loads(seen.read_text())["AWS_DEFAULT_REGION"] is None


@pytest.mark.parametrize("name", ["BACKUP_S3_KEY_ID", "BACKUP_S3_KEY_SECRET"])
def test_round_to_an_s3_bucket_refuses_a_missing_key(app, sending, name):
    # The keys of the Cellar add-on never stand in for those of an S3 bucket.
    env, _, _ = sending
    s3 = {k: v for k, v in s3_destination(env).items() if k != name}
    run = app.run("backup-send.sh", **s3, CELLAR_ADDON_KEY_ID="test-key-id", CELLAR_ADDON_KEY_SECRET="test-key-secret")
    assert run.returncode == 1 and f"{name} is not set" in run.stderr
    assert not any(c.startswith("restic") for c in app.calls())


@pytest.mark.parametrize("repository", ["s3:http://s3.example.test/greycat-backups", "/tmp/restic", "rest:https://x"])
def test_round_refuses_a_repository_other_than_s3_over_https(app, sending, repository):
    env, _, _ = sending
    run = app.run("backup-send.sh", **{**env, "RESTIC_REPOSITORY": repository})
    assert run.returncode == 1 and "RESTIC_REPOSITORY is not an s3:https:// address" in run.stderr
    assert not any(c.startswith("restic") for c in app.calls())


def test_round_refuses_an_unknown_destination(app, sending):
    env, _, _ = sending
    run = app.run("backup-send.sh", **{**env, "BACKUP_DESTINATION": "gcs"})
    assert run.returncode == 1 and 'BACKUP_DESTINATION is "gcs": cellar or s3' in run.stderr
    assert not any(c.startswith("restic") for c in app.calls())


def test_restic_for_the_operator_gives_restic_the_cellar_keys_under_its_own_names(app, sending):
    # The application holds CELLAR_ADDON_KEY_*, restic reads AWS_*: bin/restic alone finds no credentials on Clever
    # Cloud. The fake restic fails on a missing AWS_ACCESS_KEY_ID.
    env, archives, _ = sending
    archive(archives, "one.gcbkp", "first")
    assert app.run("backup-send.sh", **env).returncode == 0
    run = app.run("restic.sh", "snapshots", "--tag", "greycat-backup", "--host", "greycat", **env)
    assert run.returncode == 0, run.stderr
    (snapshot,) = json.loads(run.stdout)
    assert snapshot["tags"][0] == "greycat-backup"
    assert app.calls()[-1] == "restic snapshots --tag greycat-backup --host greycat"
    secrets = ("test-key-id", "test-key-secret", "test-restic-password")
    assert not any(secret in run.stdout + run.stderr for secret in secrets)


def test_restic_for_the_operator_gives_restic_the_keys_of_an_s3_bucket(app, sending, tmp_path):
    env, _, _ = sending
    seen = tmp_path / "seen.json"
    run = app.run("restic.sh", "snapshots", "--tag", "greycat-backup", "--host", "greycat",
                  **{**s3_destination(env), "BACKUP_COMPRESSION": "max"}, FAKE_RESTIC_SEEN=str(seen))
    assert run.returncode == 0, run.stderr
    # The commands of the operator, a prune included, compress as the scheduled rounds do.
    assert json.loads(seen.read_text())["AWS_ACCESS_KEY_ID"] == "test-s3-key-id"
    assert json.loads(seen.read_text())["RESTIC_COMPRESSION"] == "max"
    assert not any(secret in run.stdout + run.stderr for secret in ("test-s3-key", "test-restic-password"))


@pytest.mark.parametrize("changes, message", [
    ({"SCENARIO_ROLE": "greycat"}, "runs on the backup application only"),
    ({"CELLAR_ADDON_KEY_ID": ""}, "CELLAR_ADDON_KEY_ID is not set"),
    ({"BACKUP_DESTINATION": "s3"}, "BACKUP_S3_KEY_ID is not set"),
])
def test_restic_for_the_operator_refuses_another_application_or_a_missing_key(app, sending, changes, message):
    env, _, _ = sending
    run = app.run("restic.sh", "snapshots", **{**env, **changes})
    assert run.returncode == 1 and message in run.stderr
    assert not any(c.startswith("restic") for c in app.calls())


def test_restic_for_the_operator_needs_a_command(app, sending):
    env, _, _ = sending
    run = app.run("restic.sh", **env)
    assert run.returncode == 1 and "usage: clevercloud/restic.sh" in run.stderr


def test_restic_for_the_operator_dumps_the_archive_byte_for_byte(app, sending, tmp_path):
    # The restore steps redirect the dump into store/restore-requested.gcbkp.
    env, archives, state = sending
    archive(archives, "one.gcbkp", "first archive éÿ")
    assert app.run("backup-send.sh", **env).returncode == 0
    (snapshot,) = json.loads(state.read_text())
    target = tmp_path / "restore-requested.gcbkp"
    with open(target, "wb") as out:
        process = subprocess.Popen([str(app.home / "clevercloud" / "restic.sh"), "dump", snapshot["id"],
                                    "/greycat.gcbkp"], stdout=out, stderr=subprocess.PIPE,
                                   env={**app.env, **env}, cwd=app.tmp, start_new_session=True)
        app.processes.append(process)
        assert process.wait(timeout=SECONDS) == 0, process.stderr.read()
    assert target.read_bytes() == (archives / "one.gcbkp").read_bytes()


def test_restic_for_the_operator_is_stopped_at_its_bound(app, sending):
    env, _, _ = sending
    run = app.run("restic.sh", "snapshots", **env, FAKE_RESTIC_SLEEP="10", SCENARIO_TEST_RESTIC_SECONDS="1")
    assert run.returncode == 1 and "restic snapshots did not finish in 1 s" in run.stderr


def test_restic_for_the_operator_ends_on_ctrl_c(app, sending):
    # Ctrl-C sends SIGINT to the process group of the terminal. A timeout without --foreground would move restic out
    # of that group: the signal would reach the script alone, which would wait for restic until the bound.
    env, _, _ = sending
    process = app.start("restic.sh", "snapshots", **env, FAKE_RESTIC_SLEEP="20")
    deadline = time.monotonic() + SECONDS
    while "restic snapshots" not in app.calls():
        assert time.monotonic() < deadline, "restic never started"
        time.sleep(0.05)
    os.killpg(process.pid, signal.SIGINT)
    assert process.wait(timeout=5) != 0


def healthy(port):
    deadline = time.monotonic() + SECONDS
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as answer:
                return answer.status
        except OSError:
            time.sleep(0.2)
    pytest.fail(f"the health server does not answer on port {port}")


def test_backup_start_creates_the_repository_once(app, sending, tmp_path):
    env, _, state = sending
    state.unlink()
    port = free_port()
    process = app.start("backup.sh", **env, SCENARIO_TEST_HEALTH_PORT=str(port))
    assert healthy(port) == 200
    process.terminate()
    assert process.wait(timeout=SECONDS) == 0
    assert "restic init" in app.calls()
    assert json.loads(state.read_text()) == []


def refused(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).close()
    except OSError:
        return True
    return False


def test_no_process_of_a_script_outlives_its_test(app, sending):
    # Killing the script alone, as below, would leave its health server orphaned and up: the group must end.
    env, _, _ = sending
    port = free_port()
    process = app.start("backup.sh", **env, SCENARIO_TEST_HEALTH_PORT=str(port))
    assert healthy(port) == 200
    process.kill()
    process.wait(timeout=SECONDS)
    assert healthy(port) == 200  # the orphan still answers: only the end of the process group stops it
    end_group(process)
    assert refused(port)


def test_the_health_server_listens_on_the_loopback_only_in_the_tests(app, sending):
    text = (ROOT / "clevercloud" / "common.sh").read_text()
    assert '--bind "${SCENARIO_TEST_HEALTH_BIND:-0.0.0.0}"' in text  # the platform reaches it from outside the instance
    env, _, _ = sending
    port = free_port()
    process = app.start("backup.sh", **env, SCENARIO_TEST_HEALTH_PORT=str(port))
    assert healthy(port) == 200
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # no packet is sent: this only picks the address of the machine
            address = probe.getsockname()[0]
        except OSError:
            address = None
    if address is None or address.startswith("127."):
        pytest.skip("the machine has no address other than the loopback")
    with pytest.raises(OSError):
        socket.create_connection((address, port), timeout=2).close()
    process.terminate()
    assert process.wait(timeout=SECONDS) == 0


def test_backup_start_creates_the_repository_in_an_s3_bucket(app, sending, tmp_path):
    env, _, state = sending
    state.unlink()
    seen = tmp_path / "seen.json"
    port = free_port()
    process = app.start("backup.sh", **s3_destination(env), SCENARIO_TEST_HEALTH_PORT=str(port), FAKE_RESTIC_SEEN=str(seen))
    assert healthy(port) == 200
    process.terminate()
    assert process.wait(timeout=SECONDS) == 0
    assert "restic init" in app.calls() and json.loads(state.read_text()) == []
    assert json.loads(seen.read_text())["AWS_SECRET_ACCESS_KEY"] == "test-s3-key-secret"


def test_backup_start_refuses_a_missing_compression(app, sending):
    env, _, _ = sending
    run = app.run("backup.sh", **{k: v for k, v in env.items() if k != "BACKUP_COMPRESSION"})
    assert run.returncode == 1 and "BACKUP_COMPRESSION is not set" in run.stderr
    assert not any(c.startswith("restic") for c in app.calls())


def test_backup_start_opens_the_repository_within_its_named_bound(app, sending):
    # OPEN_SECONDS of clevercloud/common.sh: a constant changed, or swapped with another, fails here.
    env, _, _ = sending
    recording_timeout(app)
    port = free_port()
    process = app.start("backup.sh", **env, SCENARIO_TEST_HEALTH_PORT=str(port))
    assert healthy(port) == 200
    process.terminate()
    assert process.wait(timeout=SECONDS) == 0
    assert "timeout 120 bin/restic cat config" in app.calls(), app.calls()


def test_backup_start_creates_the_repository_within_its_named_bound(app, sending):
    # restic init bounded by another constant, such as LISTING_SECONDS, fails here.
    env, _, state = sending
    state.unlink()
    recording_timeout(app)
    port = free_port()
    process = app.start("backup.sh", **env, SCENARIO_TEST_HEALTH_PORT=str(port))
    assert healthy(port) == 200
    process.terminate()
    assert process.wait(timeout=SECONDS) == 0
    calls = [c for c in app.calls() if c.startswith("timeout ") and " bin/restic " in c]
    assert [c.split()[1:4] for c in calls] == [["120", "bin/restic", "cat"], ["120", "bin/restic", "init"]], calls


def test_backup_start_stops_when_the_repository_cannot_be_created(app, sending):
    # A bucket refused or wrong Cellar keys: the start stops, instead of answering the health check.
    env, _, state = sending
    state.unlink()
    run = app.run("backup.sh", **env, FAKE_RESTIC_INIT_CODE="1")
    assert run.returncode == 1 and "cannot create its repository" in run.stderr
    assert "restic repository created" not in run.stdout


def test_backup_start_refuses_a_repository_it_cannot_open(app, sending):
    env, _, _ = sending
    run = app.run("backup.sh", **env, FAKE_RESTIC_CONFIG_CODE="12")
    assert run.returncode == 1 and "cannot open its repository (code 12)" in run.stderr


def test_backup_start_refuses_an_unmounted_store(app, sending):
    env, _, _ = sending
    run = app.run("backup.sh", **{**env, "FAKE_MOUNTS": ""})
    assert run.returncode == 1 and "not mounted" in run.stderr
