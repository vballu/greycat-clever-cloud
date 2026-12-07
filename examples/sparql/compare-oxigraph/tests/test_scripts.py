"""Tests of the shell scripts that run on the Oxigraph application, offline.

prerun.sh installs fake Oxigraph, uv and restic releases from local directories, checked against their SHA-256
checksums. run.sh and backup.sh start fake Oxigraph, Python and curl programs that record their calls.
"""

import bz2
import hashlib
import io
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VERSION = "0.5.13"
COMMON = (ROOT / "clevercloud" / "common.sh").read_text()
# The releases of uv and Python, read from their one declaration.
UV_VERSION = re.search(r'^UV_VERSION="([0-9.]+)"$', COMMON, re.MULTILINE).group(1)
PYTHON_VERSION = re.search(r'^PYTHON_VERSION="([0-9.]+)"$', COMMON, re.MULTILINE).group(1)
RESTIC_VERSION = "0.20.0"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def script(text):
    return f"#!/usr/bin/env bash\n{text}\n"


@pytest.fixture
def releases(tmp_path):
    """Local release directories with fake Oxigraph, uv and restic, and the settings that point prerun.sh to them."""
    calls = tmp_path / "calls.txt"
    base = tmp_path / "releases"
    oxigraph = base / "oxigraph" / f"v{VERSION}" / f"oxigraph_v{VERSION}_x86_64_linux_gnu"
    oxigraph.parent.mkdir(parents=True)
    oxigraph.write_text(script(f'echo "oxigraph {VERSION}"'))
    # The fake uv makes a virtual environment whose python is the Python of the tests, and records its calls.
    uv = script(f'echo "uv $*" >> "{calls}"\n'
                f'if [ "$1" = venv ]; then for a; do last="$a"; done; mkdir -p "$last/bin"; '
                f'ln -s "{sys.executable}" "$last/bin/python"; fi')
    archive = base / "uv" / UV_VERSION / "uv-x86_64-unknown-linux-gnu.tar.gz"
    archive.parent.mkdir(parents=True)
    with tarfile.open(archive, "w:gz") as tar:
        data = uv.encode()
        info = tarfile.TarInfo("uv-x86_64-unknown-linux-gnu/uv")
        info.size, info.mode = len(data), 0o755
        tar.addfile(info, io.BytesIO(data))
    restic = base / "restic" / f"v{RESTIC_VERSION}" / f"restic_{RESTIC_VERSION}_linux_amd64.bz2"
    restic.parent.mkdir(parents=True)
    restic.write_bytes(bz2.compress(script('echo "restic 0.20.0"').encode()))
    env = {"OXIGRAPH_VERSION": VERSION, "OXIGRAPH_SHA256": sha256(oxigraph), "OXIGRAPH_TEST_UV_SHA256": sha256(archive),
           "RESTIC_VERSION": RESTIC_VERSION, "RESTIC_SHA256": sha256(restic), "OXIGRAPH_BACKUP_INTERVAL_HOURS": "0",
           "OXIGRAPH_TEST_TOOLS": str(tmp_path / "tools"),
           "OXIGRAPH_TEST_DOWNLOAD_BASE": f"file://{base / 'oxigraph'}",
           "OXIGRAPH_TEST_UV_DOWNLOAD_BASE": f"file://{base / 'uv'}",
           "OXIGRAPH_TEST_RESTIC_DOWNLOAD_BASE": f"file://{base / 'restic'}"}
    return env, calls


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


def run_script(command, timeout, **options):
    """subprocess.run for a script, in a process group of its own, killed whole once it ends or times out: no fake
    program it started (several sleep for 300 s) outlives the test."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True, **options)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # PermissionError: macOS, only ended processes are left
            pass
        process.wait(timeout=timeout)
        process.stdout.close()
        process.stderr.close()
        assert group_gone(process.pid), f"processes of {command} are still running"
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def test_no_process_of_a_script_outlives_its_test(tmp_path):
    # subprocess.run kills the script alone on its timeout: what it started in the background would stay up.
    marker = tmp_path / "child"
    command = ["bash", "-c", f'sleep 300 & echo "$!" > "{marker}"; wait']
    with pytest.raises(subprocess.TimeoutExpired):
        run_script(command, timeout=1)
    child = int(marker.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def bash(path, env, timeout=30):
    """Runs a script from /, never from its own folder: the platform runs the commands from the root of the
    repository, and each script moves to its own folder first."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("OXIGRAPH_", "UV_", "RESTIC_", "CELLAR_"))}
    return run_script(["bash", str(path)], timeout, env={**clean, **env}, cwd="/")


PRERUN = ROOT / "clevercloud" / "prerun.sh"


def test_prerun_installs_the_verified_tools(releases):
    env, calls = releases
    done = bash(PRERUN, env)
    assert done.returncode == 0, done.stderr
    tools = Path(env["OXIGRAPH_TEST_TOOLS"])
    assert (tools / "bin" / f"oxigraph-{VERSION}").stat().st_mode & 0o111
    assert (tools / "bin" / f"uv-{UV_VERSION}").stat().st_mode & 0o111
    assert (tools / "venv" / "bin" / "python").exists()
    assert "backup off: restic not installed" in done.stdout and not (tools / "bin" / "restic").exists()
    uv = calls.read_text().splitlines()
    assert uv[0] == f"uv venv --quiet --managed-python --python {PYTHON_VERSION} {tools / 'venv'}"
    assert uv[1].startswith("uv pip install --quiet --python") and "--require-hashes --no-deps -r requirements.txt" in uv[1]


def test_prerun_installs_restic_when_the_backup_is_on(releases):
    env, _ = releases
    done = bash(PRERUN, {**env, "OXIGRAPH_BACKUP_INTERVAL_HOURS": "6"})
    assert done.returncode == 0, done.stderr
    restic = Path(env["OXIGRAPH_TEST_TOOLS"]) / "bin" / "restic"
    assert restic.read_text().endswith('echo "restic 0.20.0"\n') and restic.stat().st_mode & 0o111


def test_prerun_skips_what_is_already_installed(releases):
    env, calls = releases
    assert bash(PRERUN, {**env, "OXIGRAPH_BACKUP_INTERVAL_HOURS": "6"}).returncode == 0
    done = bash(PRERUN, {**env, "OXIGRAPH_BACKUP_INTERVAL_HOURS": "6"})
    assert done.returncode == 0, done.stderr
    assert "Oxigraph 0.5.13 already installed" in done.stdout and "restic 0.20.0 already installed" in done.stdout
    assert "loader packages already installed" in done.stdout and len(calls.read_text().splitlines()) == 2


def test_prerun_bounds_each_download_of_uv_in_time(releases, tmp_path):
    """uv venv and uv pip install download Python and the packages with a deadline per read only: a server that
    trickles its answer would hold the deployment. Each call goes through timeout 1800."""
    env, calls = releases
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "timeout").write_text(script(f'echo "timeout $1 $(basename "$2") $3" >> "{calls}"\nshift\nexec "$@"'))
    (fake / "timeout").chmod(0o755)
    done = bash(PRERUN, {**env, "PATH": f"{fake}:{os.environ['PATH']}"})
    assert done.returncode == 0, done.stderr
    lines = calls.read_text().splitlines()
    assert f"timeout 1800 uv-{UV_VERSION} venv" in lines and f"timeout 1800 uv-{UV_VERSION} pip" in lines


@pytest.mark.parametrize("name", ["OXIGRAPH_SHA256", "OXIGRAPH_TEST_UV_SHA256"])
def test_prerun_refuses_a_wrong_checksum(releases, name):
    env, _ = releases
    done = bash(PRERUN, {**env, name: "0" * 64})
    assert done.returncode == 1 and "does not match its pinned SHA-256 checksum" in done.stderr
    tools = Path(env["OXIGRAPH_TEST_TOOLS"])
    assert not (tools / "venv").exists()
    if name == "OXIGRAPH_SHA256":
        assert not (tools / "bin" / f"oxigraph-{VERSION}").exists()


def test_prerun_refuses_a_wrong_restic_checksum(releases):
    env, _ = releases
    done = bash(PRERUN, {**env, "OXIGRAPH_BACKUP_INTERVAL_HOURS": "6", "RESTIC_SHA256": "0" * 64})
    assert done.returncode == 1 and "restic_0.20.0_linux_amd64.bz2 does not match" in done.stderr
    assert not (Path(env["OXIGRAPH_TEST_TOOLS"]) / "bin" / "restic").exists()


@pytest.mark.parametrize("name", ["OXIGRAPH_VERSION", "OXIGRAPH_SHA256", "RESTIC_VERSION", "RESTIC_SHA256",
                                  "OXIGRAPH_BACKUP_INTERVAL_HOURS"])
def test_prerun_needs_every_setting_of_the_module(releases, name):
    """The restic release has no default in the script: the module alone declares it (restic_release), and an absent
    value stops the deployment before any download."""
    env, _ = releases
    done = bash(PRERUN, {k: v for k, v in env.items() if k != name})
    assert done.returncode != 0 and name in done.stderr
    assert not (Path(env["OXIGRAPH_TEST_TOOLS"]) / "bin").exists()


def test_uv_python_and_the_port_are_declared_once():
    """The releases of uv and Python and the port 8080 are declared once: common.sh declares each, the scripts read it
    there, and the module declares the port once, as local.platform_port."""
    files = [*(path for path in (ROOT / "clevercloud").glob("*") if path.is_file()), *(ROOT / "docs").glob("*.md")]
    for value in (UV_VERSION, PYTHON_VERSION, re.search(r'^UV_SHA256="([0-9a-f]{64})"$', COMMON, re.M).group(1)):
        assert [path.name for path in files if value in path.read_text()] == ["common.sh"], value
    scripts = [path for path in (ROOT / "clevercloud").glob("*") if path.is_file()]
    assert [path.name for path in scripts if "8080" in path.read_text()] == ["common.sh"]
    assert len(re.findall(r"\b8080\b", (ROOT / "main.tf").read_text())) == 1
    table = (ROOT / "docs" / "how-it-works.md").read_text()
    assert "| uv | `UV_VERSION` | `clevercloud/common.sh`" in table and "| restic | 0.20.0 | `restic_release`" in table


def test_the_commands_of_the_documentation_take_the_python_release_of_common_sh():
    """Two commands of the documentation name the minor release of Python, 3.15: it is the one of PYTHON_VERSION."""
    minor = ".".join(PYTHON_VERSION.split(".")[:2])
    found = re.findall(r"--python(?:-version)? (3\.[0-9]+)\b", "\n".join(
        path.read_text() for path in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]))
    assert len(found) >= 2 and set(found) == {minor}, found


def test_common_sh_sets_the_releases(tmp_path):
    """common.sh, sourced, sets the three releases and nothing that fails under set -u."""
    done = subprocess.run(["bash", "-c", 'set -euo pipefail; source "$1"; echo "$UV_VERSION $UV_SHA256 $PYTHON_VERSION"',
                           "-", str(ROOT / "clevercloud" / "common.sh")], capture_output=True, text=True, timeout=10,
                          env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    version, sha, python = done.stdout.split()
    assert version == UV_VERSION and len(sha) == 64 and python == PYTHON_VERSION


# --- run.sh ----------------------------------------------------------------------------------------------------------

PASSWORD = "test-gate-password"  # fake test value


def fake_mountpoint(folder, mounted):
    """A mountpoint command in folder that finds mounted, a path, mounted, as the FS Bucket would be; nothing else."""
    fake = folder / "mountpoint"
    fake.write_text(script(f'[ "$1" = -q ] && [ -n "$2" ] && [ "$2" = "{mounted}" ]'))
    fake.chmod(0o755)


def store_of(tmp_path):
    """The store of the copy of the module folder that launch and the backup tests make: data/store on the mount."""
    return tmp_path / "app" / "data" / "store"


def launch(tmp_path, oxigraph="exec sleep 300", python="exec sleep 300", curl="exit 0", optimize="exit 0", mounted=True,
           **settings):
    """Starts a copy of run.sh. Each fake program records its call in calls.txt, then runs its text. The fake
    Oxigraph runs `optimize` (the creation of a new store) on its own text. The FS Bucket is mounted on data/ of the
    copy of the module folder (mounted True), not mounted (False), or the instance has no mountpoint command (None)."""
    oxigraph = f'if [ "$1" = optimize ]; then {optimize}; fi\n{oxigraph}'
    app, tools, path = tmp_path / "app", tmp_path / "tools", tmp_path / "path"
    (app / "clevercloud").mkdir(parents=True)
    (tools / "bin").mkdir(parents=True)
    (tools / "venv" / "bin").mkdir(parents=True)
    path.mkdir()
    for name in ("run.sh", "common.sh"):
        shutil.copy(ROOT / "clevercloud" / name, app / "clevercloud" / name)
    if mounted is not None:
        fake_mountpoint(path, app / "data" if mounted else "")
    calls = tmp_path / "calls.txt"
    fakes = {tools / "bin" / f"oxigraph-{VERSION}": ("oxigraph", oxigraph), tools / "venv" / "bin" / "python": ("python", python),
             path / "curl": ("curl", curl)}
    for fake, (name, text) in fakes.items():
        fake.write_text(script(f'echo "{name} $*" >> "{calls}"\necho "{name} env $(env | grep -c PASSWORD)" >> "{calls}"\n{text}'))
        fake.chmod(0o755)
    for name in ("bash", "mkdir", "dirname", "sleep", "seq", "kill", "env", "grep", "cat"):
        if not (path / name).exists():
            (path / name).symlink_to(shutil.which(name))
    env = {"PATH": str(path), "OXIGRAPH_TEST_TOOLS": str(tools), "OXIGRAPH_VERSION": VERSION,
           "OXIGRAPH_PASSWORD": PASSWORD, "OXIGRAPH_START_SECONDS": "20", "OXIGRAPH_WRITABLE": "0",
           "OXIGRAPH_UNION_DEFAULT_GRAPH": "0", "OXIGRAPH_QUERY_PAGE": "0", **settings}
    started = time.time()
    done = run_script(["bash", str(app / "clevercloud" / "run.sh")], 60, env=env, cwd="/")
    lines = calls.read_text().splitlines() if calls.exists() else []
    return done, lines, time.time() - started


def test_the_start_stops_before_anything_without_the_fs_bucket(tmp_path):
    """run.sh serves data/store of the module folder, where main.tf mounts the FS Bucket: without the mount, the store
    would live on the local disk of the instance, lost at the next deployment, with no error."""
    done, lines, _ = launch(tmp_path, mounted=False)
    assert done.returncode == 1 and f"{tmp_path / 'app' / 'data'} is not a mount point" in done.stderr
    assert lines == [] and not store_of(tmp_path).exists()


def test_the_start_stops_before_anything_without_the_mountpoint_command(tmp_path):
    done, lines, _ = launch(tmp_path, mounted=None)
    assert done.returncode == 1 and "mountpoint is missing" in done.stderr
    assert lines == [] and not store_of(tmp_path).exists()


@pytest.mark.parametrize("name", ["OXIGRAPH_WRITABLE", "OXIGRAPH_UNION_DEFAULT_GRAPH", "OXIGRAPH_OPTIMIZE_AFTER_LOAD",
                                  "OXIGRAPH_QUERY_PAGE"])
def test_a_switch_written_otherwise_than_1_or_0_stops_before_anything(tmp_path, name):
    done, lines, _ = launch(tmp_path, **{name: "yes"})
    assert done.returncode == 1 and name in done.stderr
    assert lines == []


@pytest.mark.parametrize("name", ["OXIGRAPH_PASSWORD", "OXIGRAPH_VERSION",
                                  "OXIGRAPH_START_SECONDS", "OXIGRAPH_WRITABLE", "OXIGRAPH_UNION_DEFAULT_GRAPH",
                                  "OXIGRAPH_QUERY_PAGE"])
def test_a_missing_setting_stops_before_anything(tmp_path, name):
    """The switches that the module always sets are required: an absent one is never read as 0."""
    done, lines, _ = launch(tmp_path, **{name: ""})
    assert done.returncode != 0 and name in done.stderr
    assert lines == []


def test_the_optimisation_switch_exists_with_load_only(tmp_path):
    done, lines, _ = launch(tmp_path, python='case "$*" in *gate.py*) exit 4 ;; esac')
    assert "the gate (gate.py) stopped (exit code 4)" in done.stderr and "OXIGRAPH_OPTIMIZE_AFTER_LOAD" not in done.stderr


def test_the_gate_gets_the_port_of_the_platform(tmp_path):
    """gate.py has no port of its own: run.sh passes PLATFORM_PORT to the gate and to the placeholder."""
    seen = tmp_path / "gate.env"
    done, _, _ = launch(tmp_path, python=f'case "$*" in *gate.py*) env > "{seen}"; exit 4 ;; esac')
    assert "PORT=8080" in seen.read_text().splitlines()


@pytest.mark.parametrize("value", ["0", "two", "-5"])
def test_a_badly_written_start_wait_stops_before_anything(tmp_path, value):
    """OXIGRAPH_START_SECONDS has no default of its own: the module sets it (start_seconds)."""
    done, lines, _ = launch(tmp_path, OXIGRAPH_START_SECONDS=value)
    assert done.returncode == 1 and "OXIGRAPH_START_SECONDS is a whole number" in done.stderr
    assert lines == []


def test_a_failed_load_stops_before_serving(tmp_path):
    done, lines, _ = launch(tmp_path, python='case "$*" in *load.py*) exit 1 ;; *http.server*) exec sleep 300 ;; esac',
                            OXIGRAPH_LOADS='[{"graph": "urn:x:g", "source": "a.nt"}]')
    assert done.returncode == 1 and "load (OXIGRAPH_LOADS) failed" in done.stderr
    assert not any(line.startswith("oxigraph serve") for line in lines)


def test_the_load_gets_the_store_and_the_optimisation_switch(tmp_path):
    done, lines, _ = launch(tmp_path, oxigraph="exit 3", curl="exit 7",
                            python='case "$*" in *load.py*) exit 0 ;; *) exec sleep 300 ;; esac',
                            OXIGRAPH_LOADS='[{"graph": "urn:x:g", "source": "a.nt"}]', OXIGRAPH_OPTIMIZE_AFTER_LOAD="1")
    assert f"python clevercloud/load.py {store_of(tmp_path)} --optimize" in lines


def test_the_placeholder_serves_an_empty_directory_of_its_own(tmp_path):
    """The placeholder starts in the background: the fake load waits until the placeholder has recorded its call
    (10 s at most), then fails, so that the script never stops the placeholder before it records its call."""
    calls = tmp_path / "calls.txt"
    noted = f'for _ in $(seq 1 100); do grep -q "^python -m http.server" "{calls}" && break; sleep 0.1; done'
    done, lines, _ = launch(tmp_path, python=f'case "$*" in *load.py*) {noted}; exit 1 ;; *) exec sleep 300 ;; esac',
                            OXIGRAPH_LOADS='[{"graph": "urn:x:g", "source": "a.nt"}]')
    assert done.returncode == 1
    started = [line for line in lines if line.startswith("python -m http.server")]
    assert started == [f"python -m http.server 8080 --directory {tmp_path / 'tools' / 'health'}"]


def test_oxigraph_serves_read_only_on_a_local_address_without_the_secrets(tmp_path):
    done, lines, seconds = launch(tmp_path, python='case "$*" in *gate.py*) exit 4 ;; esac')
    assert f"oxigraph serve-read-only --location {store_of(tmp_path)} --bind 127.0.0.1:7878" in lines
    assert "oxigraph env 0" in lines  # no PASSWORD variable reaches Oxigraph
    assert "python env 1" in lines  # the gate gets OXIGRAPH_PASSWORD
    assert seconds < 30


def test_the_loader_the_placeholder_and_the_gate_get_the_variables_they_read_only(tmp_path):
    """Each program gets the variables it reads only: the gate, public, never holds the backup password or the Cellar
    keys, and the loader never holds the backup or gate passwords."""
    seen = {name: tmp_path / f"{name}.env" for name in ("load", "gate", "placeholder")}
    wait = f'for _ in $(seq 1 100); do [ -s "{seen["placeholder"]}" ] && break; sleep 0.1; done'
    python = (f'case "$*" in *load.py*) {wait}; env > "{seen["load"]}"; exit 0 ;; '
              f'*gate.py*) env > "{seen["gate"]}"; exit 4 ;; '
              f'*http.server*) env > "{seen["placeholder"]}"; exec sleep 300 ;; esac')
    done, _, _ = launch(tmp_path, python=python, OXIGRAPH_LOADS='[{"graph": "urn:x:g", "source": "a.nt"}]',
                        OXIGRAPH_LOAD_BUCKET="data-sets", OXIGRAPH_LOAD_STEP_SECONDS="60", OXIGRAPH_USER="reader",
                        RESTIC_PASSWORD="test-restic", CELLAR_ADDON_HOST="cellar.example.test",
                        CELLAR_ADDON_KEY_ID="test-key-id", CELLAR_ADDON_KEY_SECRET="test-cellar", PORT="8080",
                        OXIGRAPH_BACKUP_S3_KEY_ID="test-s3-id", OXIGRAPH_BACKUP_S3_KEY_SECRET="test-s3-secret")
    assert "the gate (gate.py) stopped (exit code 4)" in done.stderr, done.stderr
    names = {key: {line.split("=", 1)[0] for line in path.read_text().splitlines() if "=" in line}
             for key, path in seen.items()}
    assert {"OXIGRAPH_PASSWORD", "OXIGRAPH_USER", "PORT", "OXIGRAPH_UPSTREAM", "OXIGRAPH_QUERY_PAGE"} <= names["gate"]
    s3_keys = {"OXIGRAPH_BACKUP_S3_KEY_ID", "OXIGRAPH_BACKUP_S3_KEY_SECRET"}
    assert not names["gate"] & {"RESTIC_PASSWORD", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET", "OXIGRAPH_LOADS",
                                *s3_keys}
    assert not names["load"] & s3_keys and not names["placeholder"] & s3_keys
    assert {"OXIGRAPH_LOADS", "OXIGRAPH_LOAD_BUCKET", "OXIGRAPH_LOAD_STEP_SECONDS", "OXIGRAPH_BIN",
            "CELLAR_ADDON_KEY_SECRET", "TMPDIR"} <= names["load"]
    assert not names["load"] & {"OXIGRAPH_PASSWORD", "RESTIC_PASSWORD"}
    assert not names["placeholder"] & {"OXIGRAPH_PASSWORD", "RESTIC_PASSWORD", "CELLAR_ADDON_KEY_SECRET"}
    assert "PATH" in names["placeholder"]


def test_a_new_store_is_created_empty_before_serving(tmp_path):
    """Oxigraph read-only stops on a store that does not exist yet (no CURRENT file): the first start of a new
    installation without load creates an empty store first."""
    done, lines, _ = launch(tmp_path, python='case "$*" in *gate.py*) exit 4 ;; esac')
    store = store_of(tmp_path)
    assert lines.index(f"oxigraph optimize --location {store}") < lines.index(
        f"oxigraph serve-read-only --location {store} --bind 127.0.0.1:7878")
    assert f"empty store created in {store}" in done.stdout


def test_a_store_that_cannot_be_created_stops_before_serving(tmp_path):
    done, lines, _ = launch(tmp_path, optimize="exit 6")
    assert done.returncode == 6
    assert not any(line.startswith("oxigraph serve") for line in lines)


def test_an_existing_store_is_served_as_it_is(tmp_path):
    store_of(tmp_path).mkdir(parents=True)
    (store_of(tmp_path) / "CURRENT").write_text("MANIFEST-000005\n")
    done, lines, _ = launch(tmp_path, python='case "$*" in *gate.py*) exit 4 ;; esac')
    assert not any(line.startswith("oxigraph optimize") for line in lines)


def test_writable_and_union_default_graph(tmp_path):
    done, lines, _ = launch(tmp_path, python='case "$*" in *gate.py*) exit 4 ;; esac', OXIGRAPH_WRITABLE="1",
                            OXIGRAPH_UNION_DEFAULT_GRAPH="1")
    assert f"oxigraph serve --location {store_of(tmp_path)} --bind 127.0.0.1:7878 --union-default-graph" in lines
    assert "Oxigraph accepts writes" in done.stdout


def test_an_oxigraph_that_dies_at_start_stops_the_script(tmp_path):
    done, lines, seconds = launch(tmp_path, oxigraph="exit 3", curl="exit 7")
    assert done.returncode == 1 and "Oxigraph does not answer" in done.stderr
    assert seconds < 30
    assert not any("gate.py" in line for line in lines)


def test_an_oxigraph_that_never_answers_stops_the_script_after_the_wait(tmp_path):
    done, _, seconds = launch(tmp_path, curl="exit 7", OXIGRAPH_START_SECONDS="2")
    assert done.returncode == 1 and "more than 2 s" in done.stderr and seconds < 30


def test_a_gate_that_stops_stops_the_script(tmp_path):
    """The gate stops (no password, port taken): Oxigraph never stays in service without it."""
    done, _, seconds = launch(tmp_path, python='case "$*" in *gate.py*) exit 4 ;; esac')
    assert done.returncode == 1 and "the gate (gate.py) stopped (exit code 4)" in done.stderr
    assert seconds < 30


def test_an_oxigraph_that_stops_stops_the_script(tmp_path):
    done, _, seconds = launch(tmp_path, oxigraph="sleep 2; exit 5")
    assert done.returncode == 1 and "Oxigraph stopped (exit code 5)" in done.stderr
    assert seconds < 30


# --- backup.sh -------------------------------------------------------------------------------------------------------


def test_oxigraph_never_gets_a_secret_of_the_backup():
    """Oxigraph runs beside the public gate: every key of the backup is removed from its environment."""
    text = (ROOT / "clevercloud" / "run.sh").read_text()
    for name in ("OXIGRAPH_PASSWORD", "RESTIC_PASSWORD", "CELLAR_ADDON_KEY_ID", "CELLAR_ADDON_KEY_SECRET",
                 "OXIGRAPH_BACKUP_S3_KEY_ID", "OXIGRAPH_BACKUP_S3_KEY_SECRET"):
        assert f"-u {name} " in text, name


def copy_backup_script(app):
    (app / "clevercloud").mkdir(parents=True)
    for name in ("backup.sh", "common.sh"):
        shutil.copy(ROOT / "clevercloud" / name, app / "clevercloud" / name)


def mounted_on(tmp_path, folder):
    """The PATH of the tests, behind a fake mountpoint that finds folder mounted, or nothing when folder is ""."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_mountpoint(bin_dir, folder)
    return f"{bin_dir}:{os.environ['PATH']}"


def test_backup_script_runs_backup_py_with_the_installed_tools_and_the_store_on_the_mount(tmp_path):
    app, tools = tmp_path / "app", tmp_path / "tools"
    copy_backup_script(app)
    (tools / "venv" / "bin").mkdir(parents=True)
    python = tools / "venv" / "bin" / "python"
    python.write_text(script('echo "$PWD $* $OXIGRAPH_BIN $RESTIC_BIN $OXIGRAPH_BACKUP_LOCK $OXIGRAPH_BACKUP_CHECK_STAMP '
                             '$OXIGRAPH_STORE_DIR"'))
    python.chmod(0o755)
    done = bash(app / "clevercloud" / "backup.sh", {"OXIGRAPH_TEST_TOOLS": str(tools), "OXIGRAPH_VERSION": VERSION,
                                                    "PATH": mounted_on(tmp_path, app / "data")})
    assert done.returncode == 0, done.stderr
    directory, *rest = done.stdout.split()
    assert Path(directory).resolve() == app.resolve()  # the module folder, whose data/ is the FS Bucket
    assert rest == ["clevercloud/backup.py", f"{tools}/bin/oxigraph-{VERSION}", f"{tools}/bin/restic",
                    f"{tools}/backup.lock", f"{tools}/backup.last-check", str(store_of(tmp_path))]


def test_backup_script_stops_before_the_backup_without_the_fs_bucket(tmp_path):
    """The backup reads the store where run.sh keeps it: off the FS Bucket, it would send the store of the local disk."""
    app, tools = tmp_path / "app", tmp_path / "tools"
    copy_backup_script(app)
    (tools / "venv" / "bin").mkdir(parents=True)
    python = tools / "venv" / "bin" / "python"
    python.write_text(script("echo backup.py ran"))
    python.chmod(0o755)
    done = bash(app / "clevercloud" / "backup.sh", {"OXIGRAPH_TEST_TOOLS": str(tools), "OXIGRAPH_VERSION": VERSION,
                                                    "PATH": mounted_on(tmp_path, "")})
    assert done.returncode == 1 and f"{app / 'data'} is not a mount point" in done.stderr
    assert "backup.py ran" not in done.stdout


def test_the_folder_of_the_tools_is_declared_once():
    """~/.oxigraph is declared once: common.sh alone declares it, and backup.py reads no default."""
    scripts = {path.name: path.read_text() for path in (ROOT / "clevercloud").glob("*") if path.is_file()}
    assert [name for name, text in scripts.items() if ".oxigraph" in text] == ["common.sh"]
    assert [name for name, text in scripts.items() if "127.0.0.1:7878" in text] == ["common.sh"]
    for name in ("prerun.sh", "run.sh", "backup.sh"):
        assert "source " in scripts[name] and "common.sh" in scripts[name], name


def test_backup_script_loads_the_environment_of_the_application():
    """cron starts the job with an empty environment: without bash -l, every run would stop on OXIGRAPH_VERSION and
    no backup would be made."""
    first = (ROOT / "clevercloud" / "backup.sh").read_text().splitlines()[0]
    assert first == "#!/bin/bash -l"
    assert (ROOT / "clevercloud" / "backup.sh").stat().st_mode & 0o111


# --- the scheduled job of the repository ------------------------------------------------------------------------------

REPOSITORY = ROOT.parents[2]
FOLDER = ROOT.relative_to(REPOSITORY)
BACKUP_SETTINGS = {
    "OXIGRAPH_BACKUP_INTERVAL_HOURS": "6", "OXIGRAPH_BACKUP_MAX_AGE_HOURS": "12",
    "OXIGRAPH_BACKUP_CHECK_INTERVAL_HOURS": "24", "OXIGRAPH_BACKUP_SEND_TIMEOUT_HOURS": "6",
    "OXIGRAPH_BACKUP_KEEP_DAILY": "7", "OXIGRAPH_BACKUP_KEEP_WEEKLY": "4", "OXIGRAPH_BACKUP_KEEP_MONTHLY": "6",
    "OXIGRAPH_BACKUP_COMPRESSION": "auto", "OXIGRAPH_BACKUP_DESTINATION": "s3",
    "RESTIC_REPOSITORY": "s3:https://s3.example.test/bucket/oxigraph", "OXIGRAPH_BACKUP_S3_KEY_ID": "test-id",
    "OXIGRAPH_BACKUP_S3_KEY_SECRET": "test-s3", "OXIGRAPH_BACKUP_S3_REGION": "eu-west-1",
    "RESTIC_PASSWORD": "test-restic", "CELLAR_ADDON_KEY_SECRET": "test-cellar", "OXIGRAPH_WRITABLE": "0",
}


def scheduled(tmp_path, mounted=True, **settings):
    """Runs the scheduled job of the repository, deploy/linux/clevercloud/cron.sh, as cron starts it on the
    application: an empty environment, HOME only, the environment of the application in its profile. The job runs in
    a copy of the repository that holds it and the backup scripts of this module, whose data/ is mounted or not;
    backup.py is a fake that prints its arguments, its folder and its environment. Returns the run and the module
    folder of the copy."""
    repository, tools, home = tmp_path / "repository", tmp_path / "tools", tmp_path / "home"
    module = repository / FOLDER
    copy_backup_script(module)
    cron = repository / "deploy" / "linux" / "clevercloud" / "cron.sh"
    cron.parent.mkdir(parents=True)
    shutil.copy2(REPOSITORY / "deploy" / "linux" / "clevercloud" / "cron.sh", cron)
    (tools / "venv" / "bin").mkdir(parents=True)
    home.mkdir()
    python = tools / "venv" / "bin" / "python"
    python.write_text(script('echo "args $*"; echo "cwd $PWD"; env'))
    python.chmod(0o755)
    path = mounted_on(tmp_path, module / "data" if mounted else "")
    profile = {"OXIGRAPH_TEST_TOOLS": str(tools), "OXIGRAPH_VERSION": VERSION, **settings}
    (home / ".bash_profile").write_text(f"export PATH='{path}'\n"
                                        + "".join(f"export {k}='{v}'\n" for k, v in profile.items()))
    return run_script([str(cron)], 30, env={"HOME": str(home)}, cwd="/"), module


def test_the_scheduled_job_of_the_repository_runs_the_backup_of_this_application(tmp_path):
    """Clever Cloud reads clevercloud/cron.json at the root of the repository only: a cron.json in this folder would
    never run. The job of the repository runs backup.sh on the application of the role oxigraph, which main.tf sets;
    backup.py gets the backup settings, never the gate password or the load settings."""
    done, module = scheduled(tmp_path, SCENARIO_ROLE="oxigraph", OXIGRAPH_PASSWORD="test-gate", OXIGRAPH_LOADS="[]",
                             **BACKUP_SETTINGS)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[:2] == ["args clevercloud/backup.py", f"cwd {module}"]
    seen = dict(line.split("=", 1) for line in lines[2:] if "=" in line)
    assert {name: seen.get(name) for name in BACKUP_SETTINGS} == BACKUP_SETTINGS
    assert seen["OXIGRAPH_STORE_DIR"] == str(module / "data" / "store")
    assert seen["OXIGRAPH_BIN"] == f"{tmp_path / 'tools'}/bin/oxigraph-{VERSION}"
    assert not {"OXIGRAPH_PASSWORD", "OXIGRAPH_LOADS", "OXIGRAPH_VERSION", "SCENARIO_ROLE"} & set(seen)


@pytest.mark.parametrize("interval", [{"OXIGRAPH_BACKUP_INTERVAL_HOURS": "0"}, {}])
def test_the_scheduled_job_does_nothing_with_the_backup_off(tmp_path, interval):
    settings = {k: v for k, v in BACKUP_SETTINGS.items() if k != "OXIGRAPH_BACKUP_INTERVAL_HOURS"}
    done, _ = scheduled(tmp_path, SCENARIO_ROLE="oxigraph", **settings, **interval)
    assert (done.returncode, done.stdout) == (0, "")


@pytest.mark.parametrize("role", ["", "greycat", "automate"])
def test_the_scheduled_job_runs_the_backup_of_this_application_on_its_role_only(tmp_path, role):
    """Every application of the repository reads the same cron.json: another one never runs this backup, even with
    OXIGRAPH_BACKUP_INTERVAL_HOURS set."""
    done, _ = scheduled(tmp_path, SCENARIO_ROLE=role, **BACKUP_SETTINGS)
    assert done.returncode == 0 and "backup.py" not in done.stdout


def test_the_scheduled_job_backs_up_nothing_without_the_fs_bucket(tmp_path):
    done, module = scheduled(tmp_path, mounted=False, SCENARIO_ROLE="oxigraph", **BACKUP_SETTINGS)
    assert done.returncode == 1 and f"{module / 'data'} is not a mount point" in done.stderr
    assert "backup.py" not in done.stdout


def test_backup_script_keeps_every_setting_that_backup_py_reads():
    """A setting that backup.sh removes never reaches backup.py, which then stops on it at every run."""
    import re
    kept = set(re.search(r'kept="([^"]*)"', (ROOT / "clevercloud" / "backup.sh").read_text()).group(1)
               .replace("\\\n", " ").split())
    read = set(re.findall(r'"((?:OXIGRAPH|RESTIC|CELLAR)_[A-Z0-9_]+)"', (ROOT / "clevercloud" / "backup.py").read_text()))
    read |= {f"OXIGRAPH_BACKUP_KEEP_{k}" for k in ("DAILY", "WEEKLY", "MONTHLY")}
    read -= {"OXIGRAPH_PASSWORD", "RESTIC_COMPRESSION"}  # removed from Oxigraph only, and set by backup.py itself
    assert read - kept == set()


def test_backup_script_needs_the_release(tmp_path):
    app = tmp_path / "app"
    copy_backup_script(app)
    done = bash(app / "clevercloud" / "backup.sh", {"OXIGRAPH_TEST_TOOLS": str(tmp_path),
                                                    "PATH": mounted_on(tmp_path, app / "data")})
    assert done.returncode != 0 and "OXIGRAPH_VERSION" in done.stderr
