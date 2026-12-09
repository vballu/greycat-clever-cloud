"""Tests of the platform verification script, with fake tools.

verify_on_platform.sh: it refuses an archive with another checksum, a machine that is not Linux x86_64,
a missing system command, a deployed folder that is not its commit. fetch_suites.sh fetches the W3C suites at the
revision it pins, or fails.
It runs verify.sh at the requested tier (PLATFORM_VERIFY_LEVEL) in an emptied environment, and always writes its final
line with the code.

Run from the root of the repository: uv run --with pytest pytest -rfEs scripts/platform/test_platform.py
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PLATFORM = HERE / "verify_on_platform.sh"
SYSTEM = ("/usr/sbin", "/sbin", "/usr/bin", "/bin")
# the commit that the fake git gives for the checked-out folder
HEAD = "c" * 40


def system_path(folder, missing=(), fakes=()):
    """A folder of links to the system commands, except those in `missing` and those the test replaces."""
    folder.mkdir(parents=True, exist_ok=True)
    for system in SYSTEM:
        for entry in Path(system).iterdir():
            if entry.name in missing or entry.name in fakes or os.path.lexists(folder / entry.name):
                continue
            os.symlink(entry, folder / entry.name)
    return folder


def write_tool(folder, name, text):
    path = folder / name
    path.write_text("#!/usr/bin/env bash\n" + text)
    path.chmod(0o755)
    return path


# --- the platform script --------------------------------------------------------------------------------------------

def pinned(name):
    """A value pinned at the top of the platform script (UV_SHA256, RUST_VERSION…)."""
    return re.search(rf"^{name}=(\S+)$", PLATFORM.read_text(), re.M).group(1)


def platform_repo(tmp_path, verifier_code=0):
    """A fake repository: the script copied, and a fake verify.sh, a fake link_launcher.sh (whose install_greycat.sh
    records the program it installs) and a fake fetch_suites.sh, which record what they receive."""
    root = tmp_path / "repo"
    (root / "scripts" / "platform").mkdir(parents=True)
    shutil.copy(PLATFORM, root / "scripts" / "platform" / PLATFORM.name)
    (root / "extensions" / "sparql" / "server").mkdir(parents=True)
    (root / "extensions" / "sparql" / "w3c-conformance").mkdir(parents=True)
    out = tmp_path / "received"
    out.mkdir()
    # --groups: the groups of the real verify.sh, at both tiers (scripts/test_verify.py checks the real ones)
    write_tool(root / "scripts", "verify.sh", f"""if [ "$2" = --groups ]; then
  case "$1" in quick) printf 'greycat greycat\\nbridge bridge\\nother guard\\n' ;; *) printf 'greycat greycat\\ntools tools\\nbridge bridge\\nbridge-stack integration\\nbridge-debug bridge-debug\\nother guard\\n' ;; esac
  exit 0
fi
echo "$*" > {out / 'arguments'}
env > {out / 'environment'}
echo "full verification passed"
exit {verifier_code}
""")
    write_tool(root / "scripts", "link_launcher.sh",
               'mkdir -p "$1/scripts"\n'
               f'printf \'#!/usr/bin/env bash\\necho "%s" >> {out / "greycat"}\\n\' "${{1##*/repo/}}" > "$1/scripts/install_greycat.sh"\n'
               'chmod 755 "$1/scripts/install_greycat.sh"\n')
    write_tool(root / "extensions" / "sparql" / "w3c-conformance", "fetch_suites.sh",
               f"mkdir -p \"$(dirname \"$0\")/data/rdf-tests\"; touch {out / 'suites'}\n")
    return root, out


def platform_tools(tmp_path, missing=(), uname="Linux", dirty="", bad_checksum=""):
    """Fake tools: uname, curl (writes the address into the file), sha256sum (the expected checksum, except for
    `bad_checksum`), tar (fake binaries), git (a clean repository, or `dirty`), rustup-init (fake cargo and rustc)."""
    folder = tmp_path / "tools"
    fakes = ("uname", "curl", "sha256sum", "tar", "git", "cc", "unzip", "getconf")
    system_path(folder / "system", missing=missing, fakes=fakes)
    checksums = {"rustup-init": pinned("RUSTUP_SHA256"), "uv.tar.gz": pinned("UV_SHA256"), "gitleaks.tar.gz": pinned("GITLEAKS_SHA256"),
                 "nextest.tar.gz": pinned("NEXTEST_SHA256"), "tofu.zip": pinned("TOFU_SHA256")}
    cases = "\n".join(f"  */{name}) echo '{'0' * 64 if name == bad_checksum else value}  '\"$1\" ;;" for name, value in checksums.items())
    tools = {
        "uname": f'case "$1" in -s) echo {uname} ;; -m) echo x86_64 ;; esac\n',
        "getconf": "echo 16\n",
        "cc": "exit 0\n",
        # unzip: the tofu binary, a fake that prints its version
        "unzip": 'while [ $# -gt 0 ]; do [ "$1" = -d ] && dir="$2"; shift; done\n'
                 '[ -z "$dir" ] || { printf "#!/bin/sh\\necho tofu test\\n" > "$dir/tofu"; chmod 755 "$dir/tofu"; }\n',
        "curl": 'while [ $# -gt 1 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
                f'if [ "${{out##*/}}" = rustup-init ]; then cp {folder / "rustup-init.test"} "$out"; else echo "$1" > "$out"; fi\n',
        "sha256sum": f'case "$1" in\n{cases}\n  *) echo unknown ;;\nesac\n',
        "tar": 'while [ $# -gt 0 ]; do case "$1" in -C) dir="$2"; shift 2 ;; -*) shift ;; *) names="$names $1"; shift ;; esac; done\n'
               'for n in $names; do n="${n##*/}"; case "$n" in *.tar.gz) ;; *) printf "#!/bin/sh\\necho %s test\\n" "$n" > "$dir/$n"; chmod 755 "$dir/$n" ;; esac; done\n',
        "git": f'while [ "$1" = -C ]; do dir="$2"; shift 2; done\n'
               f'case "$1" in\n'
               f'  rev-parse) if [ "$2" = HEAD ]; then echo {HEAD}; else echo true; fi ;;\n'
               f'  status) printf "%s" "{dirty}" ;;\n'
               f'  *) exit 9 ;;\nesac\n',
    }
    # the fake rustup-init, served by the fake curl: it records its environment and its arguments, and puts fake cargo
    # and rustc in CARGO_HOME
    write_tool(folder, "rustup-init.test", f'env > {tmp_path / "rustup-init.env"}\necho "$*" > {tmp_path / "rustup-init.args"}\n'
               'mkdir -p "$CARGO_HOME/bin"\n'
               'for t in cargo rustc; do printf \'#!/bin/sh\\necho %s 1.100.0\\n\' "$t" > "$CARGO_HOME/bin/$t"; chmod 755 "$CARGO_HOME/bin/$t"; done\n')
    for name, text in tools.items():
        if name not in missing:
            write_tool(folder, name, text)
    return f"{folder}:{folder / 'system'}"


def run_platform(root, path, tmp_path, **extra):
    temporary = tmp_path / "temporary"
    temporary.mkdir(exist_ok=True)
    env = {"PATH": path, "HOME": str(tmp_path), "TMPDIR": str(temporary), "PORT": "8080", "CC_TEST_SECRET": "x", **extra}
    command = ["bash", str(root / "scripts" / "platform" / PLATFORM.name)]
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)


def last_line(done):
    return done.stdout.strip().splitlines()[-1]


def test_a_passing_verification_ends_with_its_line_in_a_clean_environment(tmp_path):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, CC_COMMIT_ID=HEAD)
    assert done.returncode == 0, done.stderr
    assert last_line(done) == f"VERIFY PASSED (level full, code 0, commit {HEAD}, nonce none)"
    assert (out / "suites").exists()
    # GreyCat in each program, through the launcher linked into it
    assert (out / "greycat").read_text().split() == ["extensions/sparql/server", "examples/hello", "examples/metrics"]
    assert (out / "arguments").read_text().split() == ["full"]
    env = dict(line.split("=", 1) for line in (out / "environment").read_text().splitlines() if "=" in line)
    # the variables of the platform do not reach the tests
    assert "PORT" not in env and "CC_TEST_SECRET" not in env and "CC_COMMIT_ID" not in env
    assert env["VERIFY_PROCESSES"] == pinned("PROCESSES")
    # no GreyCat or bridge setting is added: the bridge refuses a GREYCAT_ setting it does not know
    assert not [name for name in env if name.startswith(("GREYCAT_", "GC_", "BRIDGE_", "TRIPLESTORE_"))]
    assert env["PATH"].split(":")[0].endswith("/cargo/bin")
    # the installed tools are removed at the end
    assert list((tmp_path / "temporary").iterdir()) == []



def test_the_verification_has_a_new_empty_home(tmp_path):
    """uv, cargo, curl and git read settings in HOME, and a previous job can leave settings in the
    machine's own HOME. HOME is a new folder inside the work folder."""
    root, out = platform_repo(tmp_path)
    (tmp_path / ".curlrc").write_text("proxy = http://127.0.0.1:9\n")
    done = run_platform(root, platform_tools(tmp_path), tmp_path)
    assert done.returncode == 0, done.stderr
    env = dict(line.split("=", 1) for line in (out / "environment").read_text().splitlines() if "=" in line)
    home = Path(env["HOME"])
    assert home != tmp_path and home.name == "home" and home.parent.parent == tmp_path / "temporary", home
    # removed with the work folder
    assert not home.exists()


def test_the_tests_of_the_verification_scripts_write_their_files_beside_the_repository(tmp_path):
    """/tmp of a runner is much smaller than the disk of the job: the tests of the verification scripts get a folder
    beside the repository, on the disk of the job (VERIFY_BASETEMP_DIR), removed at the end. The other suites keep
    the TMPDIR of the machine, a memory file system on the runners."""
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path)
    assert done.returncode == 0, done.stderr
    env = dict(line.split("=", 1) for line in (out / "environment").read_text().splitlines() if "=" in line)
    basetemp = Path(env["VERIFY_BASETEMP_DIR"])
    assert basetemp.parent == root.parent and basetemp.name.startswith("verify-tmp."), basetemp
    assert not basetemp.exists()
    assert env["TMPDIR"] == str(tmp_path / "temporary")


def test_rustup_init_runs_in_the_clean_environment(tmp_path):
    """In the environment of the machine, a RUSTUP_DIST_SERVER over http would choose the manifest of the toolchain and
    its checksums. rustup-init runs in the emptied environment: no RUSTUP_ or CARGO_ variable of the machine, the
    official server over https, new RUSTUP_HOME and CARGO_HOME, under the work folder."""
    root, out = platform_repo(tmp_path)
    inherited = {"RUSTUP_DIST_SERVER": "http://127.0.0.1:9", "RUSTUP_UPDATE_ROOT": "http://127.0.0.1:9/rustup",
                 "RUSTUP_TOOLCHAIN": "nightly", "CARGO_HOME": str(tmp_path / "cargo-machine"),
                 "RUSTUP_HOME": str(tmp_path / "rustup-machine"), "CARGO_TARGET_DIR": str(tmp_path / "target")}
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_LEVEL="quick", **inherited)
    assert done.returncode == 0, done.stderr
    env = dict(line.split("=", 1) for line in (tmp_path / "rustup-init.env").read_text().splitlines() if "=" in line)
    assert env["RUSTUP_DIST_SERVER"] == "https://static.rust-lang.org"
    assert env["RUSTUP_UPDATE_ROOT"] == "https://static.rust-lang.org/rustup"
    work = tmp_path / "temporary"
    for name in ("RUSTUP_HOME", "CARGO_HOME", "HOME"):
        assert Path(env[name]).parent.parent == work, (name, env[name])
    assert "RUSTUP_TOOLCHAIN" not in env and "CARGO_TARGET_DIR" not in env and "PORT" not in env
    # the pinned toolchain, with rustfmt and clippy for the format and clippy steps of the bridge
    arguments = (tmp_path / "rustup-init.args").read_text().split()
    assert arguments[arguments.index("--component") + 1] == "rustfmt,clippy"
    assert arguments[arguments.index("--default-toolchain") + 1] == pinned("RUST_VERSION")
    assert "127.0.0.1" not in "".join(env.values())
    # the tests receive the same RUSTUP_HOME and CARGO_HOME
    tests = dict(line.split("=", 1) for line in (out / "environment").read_text().splitlines() if "=" in line)
    assert (tests["RUSTUP_HOME"], tests["CARGO_HOME"]) == (env["RUSTUP_HOME"], env["CARGO_HOME"])
    assert tests["RUSTUP_DIST_SERVER"] == "https://static.rust-lang.org"


@pytest.mark.parametrize("place", ["config.toml", "config"])
def test_a_cargo_configuration_above_the_repository_is_refused(tmp_path, place):
    """cargo reads the .cargo/config.toml of each parent folder of the folder it runs in: a new HOME and CARGO_HOME
    do not stop the one in the HOME of the machine, above the repository, from being read. Refused before the
    installation."""
    root, out = platform_repo(tmp_path)
    (tmp_path / ".cargo").mkdir()
    (tmp_path / ".cargo" / place).write_text('[build]\nrustc-wrapper = "/bin/false"\n')
    done = run_platform(root, platform_tools(tmp_path), tmp_path)
    assert done.returncode == 1 and f"{tmp_path}/.cargo/{place} is above the repository" in done.stderr, done.stderr
    assert last_line(done).startswith("VERIFY FAILED (level full, code 1,")
    assert "installing" not in done.stdout and not (out / "arguments").exists()


# The settings files that a verification tool reads in each parent folder of the repository
ABOVE_REPOSITORY = [".cargo/config.toml", ".cargo/config", "rust-toolchain.toml", "rust-toolchain", "rustfmt.toml",
                    ".rustfmt.toml", "clippy.toml", ".clippy.toml", "uv.toml", "pyproject.toml",
                    ".python-version", ".python-versions", "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "tox.ini",
                    "setup.cfg", "conftest.py"]


def test_the_script_refuses_the_whole_list_above_the_repository():
    listed = re.search(r"ABOVE_REPOSITORY=\(([^)]*)\)", PLATFORM.read_text()).group(1).split()
    assert listed == ABOVE_REPOSITORY


@pytest.mark.parametrize("name", ABOVE_REPOSITORY)
@pytest.mark.parametrize("depth", [1, 2], ids=["parent", "grandparent"])
def test_a_tool_setting_above_the_repository_is_refused(tmp_path, name, depth):
    """Not only .cargo: rust-toolchain.toml would replace cargo and rustc, rustfmt.toml (disable_all_formatting) and
    clippy.toml would weaken the format and clippy steps, uv.toml the package index and the
    checksums of the Pythons, pytest.ini would silently remove tests and conftest.py would run code. Each file of the
    list, in a parent folder of the repository, stops everything before the installation."""
    root, out = platform_repo(tmp_path / "machine" / "builds")
    above = root.parents[depth - 1]
    (above / name).parent.mkdir(parents=True, exist_ok=True)
    (above / name).write_text("[test]\n")
    done = run_platform(root, platform_tools(tmp_path), tmp_path)
    assert done.returncode == 1 and f"{above}/{name} is above the repository" in done.stderr, done.stderr
    assert last_line(done).startswith("VERIFY FAILED (level full, code 1,")
    assert "installing" not in done.stdout and not (out / "arguments").exists()


def test_a_failing_verification_ends_with_its_code(tmp_path):
    root, _ = platform_repo(tmp_path, verifier_code=3)
    done = run_platform(root, platform_tools(tmp_path), tmp_path)
    assert done.returncode == 3
    assert last_line(done) == f"VERIFY FAILED (level full, code 3, commit {HEAD}, nonce none)"


def test_the_processes_and_one_step_can_be_set_on_the_application(tmp_path):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, VERIFY_PROCESSES="12", PLATFORM_VERIFY_STEP="tools")
    # a single step: partial verification, code 3
    assert done.returncode == 3, done.stderr
    assert (out / "arguments").read_text().split() == ["full", "--step", "tools"]
    assert "VERIFY_PROCESSES=12" in (out / "environment").read_text()


def test_the_quick_tier_skips_the_w3c_suites(tmp_path):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_LEVEL="quick")
    assert done.returncode == 0, done.stderr
    assert (out / "arguments").read_text().split() == ["quick"]
    assert not (out / "suites").exists()
    assert "verification, level quick" in done.stdout


def test_an_unknown_tier_fails_before_the_installation(tmp_path):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_LEVEL="quick; ls")
    assert done.returncode == 1 and "PLATFORM_VERIFY_LEVEL" in done.stderr and "; ls" not in done.stderr
    assert last_line(done).startswith("VERIFY FAILED (level unknown, code 1,")
    assert "installing" not in done.stdout and not (out / "arguments").exists()


def test_in_the_ci_the_commit_of_the_job_must_be_the_one_checked_out(tmp_path):
    """The final line gives the commit of the verified folder. In a job, CC_COMMIT_ID is the commit of the runner and
    counts for nothing; GITHUB_SHA must be the checked-out commit, or everything stops before the installation."""
    root, out = platform_repo(tmp_path)
    ci = {**CI_PUSH, **CI_GROUP, "GITHUB_REF": "refs/heads/develop", "CC_COMMIT_ID": "ab12" * 10}
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **ci)
    assert done.returncode == 0, done.stderr
    assert last_line(done) == f"VERIFY PASSED (level full, group greycat, code 0, commit {HEAD}, nonce none)"
    for sha, said in (("cd34" * 10, "GITHUB_SHA is not the commit checked out"), (None, "GITHUB_SHA is missing")):
        (out / "arguments").unlink(missing_ok=True)
        extra = {name: value for name, value in ci.items() if name != "GITHUB_SHA"}
        if sha:
            extra["GITHUB_SHA"] = sha
        done = run_platform(root, platform_tools(tmp_path), tmp_path, **extra)
        assert done.returncode == 1 and said in done.stderr, done.stderr
        assert last_line(done) == f"VERIFY FAILED (level full, group greycat, code 1, commit {HEAD}, nonce none)"
        assert "installing" not in done.stdout and not (out / "arguments").exists()


@pytest.mark.parametrize("setting", ["GITHUB_SHA", "CC_COMMIT_ID"])
def test_outside_the_ci_an_announced_commit_must_be_the_one_checked_out(tmp_path, setting):
    """A Task that deploys the repository announces its commit (CC_COMMIT_ID): another folder cannot pass for it."""
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **{setting: "cd34" * 10})
    assert done.returncode == 1 and f"{setting} is not the commit checked out" in done.stderr, done.stderr
    assert last_line(done) == f"VERIFY FAILED (level full, code 1, commit {HEAD}, nonce none)"
    assert not (out / "arguments").exists()


@pytest.mark.parametrize("name", ["PLATFORM_VERIFY_GRUOP", "PLATFORM_VERIFY_LEVELS", "PLATFORM_VERIFY_"])
def test_an_unknown_setting_of_the_script_is_refused(tmp_path, name):
    """A misspelt group would be ignored, and the whole tier would run in its place."""
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **{name: "secret-value"})
    assert done.returncode == 1 and f"{name}: setting unknown to this script" in done.stderr, done.stderr
    assert "secret-value" not in done.stdout + done.stderr
    assert "installing" not in done.stdout and not (out / "arguments").exists()


def test_every_download_of_the_script_is_bounded():
    """A stalled download fails at once instead of holding the job to its timeout."""
    calls = [line for line in PLATFORM.read_text().splitlines() if re.search(r"(?<![\w./-])curl -", line)]
    assert calls
    for line in calls:
        assert "--max-time " in line and "--connect-timeout " in line, line


@pytest.mark.parametrize("name", ["rustup-init", "uv.tar.gz", "gitleaks.tar.gz", "nextest.tar.gz", "tofu.zip"])
def test_a_download_with_another_checksum_is_refused(tmp_path, name):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path, bad_checksum=name), tmp_path)
    assert done.returncode == 1 and "File refused" in done.stderr
    assert last_line(done).startswith("VERIFY FAILED (level full, code 1,")
    assert not (out / "arguments").exists()


@pytest.mark.parametrize("tools, message", [({"uname": "Darwin"}, "Linux x86_64"), ({"missing": ("unzip",)}, "unzip"),
                                            ({"missing": ("cc",)}, "cc"),
                                            ({"dirty": " M scripts/verify.sh"}, "does not match its commit")],
                         ids=["not Linux", "no unzip", "no C compiler", "modified folder"])
def test_a_machine_that_does_not_fit_fails_before_the_verification(tmp_path, tools, message):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path, **tools), tmp_path)
    assert done.returncode == 1 and message in done.stderr
    assert last_line(done).startswith("VERIFY FAILED (level full, code 1,")
    assert not (out / "arguments").exists()


def test_the_verification_can_resume_from_a_step(tmp_path):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_FROM="bridge")
    assert done.returncode == 3, done.stderr  # partial verification
    assert (out / "arguments").read_text().split() == ["full", "--from", "bridge"]


@pytest.mark.parametrize("setting", ["PLATFORM_VERIFY_STEP", "PLATFORM_VERIFY_FROM"])
@pytest.mark.parametrize("step", ["Tools", "tools; ls", "../tools"])
def test_a_wrong_step_name_is_refused(tmp_path, step, setting):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **{setting: step})
    assert done.returncode == 1 and setting in done.stderr
    assert not (out / "arguments").exists()


def test_the_pinned_rust_is_at_least_the_rust_version_of_the_bridge():
    wanted = re.search(r'^rust-version *= *"([0-9.]+)"', (HERE.parent.parent / "extensions" / "sparql" / "bridge" / "Cargo.toml").read_text(), re.M).group(1)
    have = pinned("RUST_VERSION")
    assert tuple(map(int, have.split("."))) >= tuple(map(int, (wanted.split(".") + ["0"])[:3]))



# --- the nonce of the final line ---------------------------------------------------------------------------------------

def test_the_platform_writes_the_nonce_and_keeps_it_from_the_tests(tmp_path):
    root, out = platform_repo(tmp_path)
    nonce = "0123456789abcdef" * 2
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_NONCE=nonce)
    assert done.returncode == 0, done.stderr
    assert last_line(done) == f"VERIFY PASSED (level full, code 0, commit {HEAD}, nonce {nonce})"
    assert nonce not in (out / "environment").read_text()


@pytest.mark.parametrize("nonce", ["short", "0123456789ABCDEF" * 2, "0123456789abcdef" * 2 + "0"])
def test_a_malformed_nonce_is_refused(tmp_path, nonce):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_NONCE=nonce)
    assert done.returncode == 1 and "PLATFORM_VERIFY_NONCE" in done.stderr
    assert last_line(done).endswith(", nonce none)")
    assert not (out / "arguments").exists()


# --- a reduced verification never says it is complete -------------------------------------------------------------------

@pytest.mark.parametrize("setting, scope", [("PLATFORM_VERIFY_STEP", "step guard"), ("PLATFORM_VERIFY_FROM", "from bridge")])
def test_a_reduced_verification_ends_with_a_partial_line(tmp_path, setting, scope):
    """The final line of a single step is not that of a full tier (`VERIFY PASSED (code 0, …)`)."""
    root, _ = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **{setting: scope.split()[1]})
    assert done.returncode == 3, done.stderr
    assert last_line(done) == f"VERIFY PARTIAL (level full, {scope}, code 3, commit {HEAD}, nonce none)"


# --- a partial verification is green nowhere ---------------------------------------------------------------------------

@pytest.mark.parametrize("verifier_code", [0, 3], ids=["verify.sh returns 0", "verify.sh returns 3"])
@pytest.mark.parametrize("ci", [{}, {"FORGEJO_ACTIONS": "false", "GITHUB_EVENT_NAME": "pull_request"}],
                         ids=["outside the continuous integration", "FORGEJO_ACTIONS not true"])
def test_a_partial_verification_returns_3_everywhere(tmp_path, verifier_code, ci):
    """A partial verification returns 3 without depending on any variable: a job is never green after one step, even
    if the variables that mark the continuous integration are missing."""
    root, out = platform_repo(tmp_path, verifier_code=verifier_code)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_STEP="guard", **ci)
    assert done.returncode == 3, done.stderr
    assert last_line(done) == f"VERIFY PARTIAL (level full, step guard, code 3, commit {HEAD}, nonce none)"
    assert "--accept-partial" not in (out / "arguments").read_text()


@pytest.mark.parametrize("setting", ["PLATFORM_VERIFY_STEP", "PLATFORM_VERIFY_FROM"])
def test_the_local_mode_cannot_be_passed_through_a_setting(tmp_path, setting):
    """The local mode of verify.sh (--accept-partial) never goes through a setting: a step name starts with
    a letter. Neither the continuous integration nor the platform passes it."""
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **{setting: "--accept-partial"})
    assert done.returncode == 1 and f"{setting} must be a step name" in done.stderr, done.stderr
    assert not (out / "arguments").exists()
    code_lines = [line for line in PLATFORM.read_text().splitlines() if not line.lstrip().startswith("#")]
    assert not any("accept-partial" in line for line in code_lines)
    for workflow in (HERE.parent.parent / ".forgejo" / "workflows").glob("*.yml"):
        assert "accept-partial" not in workflow.read_text(), workflow.name


def test_the_final_line_says_the_quick_tier(tmp_path):
    root, _ = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_LEVEL="quick")
    assert last_line(done) == f"VERIFY PASSED (level quick, code 0, commit {HEAD}, nonce none)"


CI_PUSH = {"FORGEJO_ACTIONS": "true", "GITHUB_EVENT_NAME": "push", "GITHUB_SHA": HEAD}
# a job of the continuous integration carries its group in its id
CI_GROUP = {"PLATFORM_VERIFY_GROUP": "greycat", "GITHUB_JOB": "verify-greycat"}


@pytest.mark.parametrize("extra, said", [
    ({**CI_PUSH, "GITHUB_REF": "refs/heads/feature/x", "PLATFORM_VERIFY_LEVEL": "quick", "PLATFORM_VERIFY_STEP": "guard"}, "PLATFORM_VERIFY_STEP is refused"),
    ({**CI_PUSH, "GITHUB_REF": "refs/heads/develop", "PLATFORM_VERIFY_LEVEL": "full", "PLATFORM_VERIFY_FROM": "tools"}, "PLATFORM_VERIFY_FROM is refused"),
    ({**CI_PUSH, "GITHUB_REF": "refs/heads/develop", "PLATFORM_VERIFY_LEVEL": "quick"}, "requires the full tier"),
    ({**CI_PUSH, "GITHUB_REF": "refs/heads/main", "PLATFORM_VERIFY_LEVEL": "quick"}, "requires the full tier"),
    ({"FORGEJO_ACTIONS": "true", "GITHUB_SHA": HEAD, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/3/head", "PLATFORM_VERIFY_LEVEL": "quick"}, "requires the full tier"),
    ({"GITHUB_ACTIONS": "true", "GITHUB_SHA": HEAD, "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/feature/x", "PLATFORM_VERIFY_STEP": "guard"}, "PLATFORM_VERIFY_STEP is refused"),
], ids=["step", "resume", "develop at the quick tier", "main at the quick tier", "pull request at the quick tier",
        "GITHUB_ACTIONS alone"])
def test_a_setting_cannot_reduce_the_verification_in_the_ci(tmp_path, extra, said):
    """In the continuous integration, a step or a resume would make the job green after one step, and the quick tier
    would pass for the full one on develop. The job fails before the installation."""
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **extra)
    assert done.returncode == 1 and said in done.stderr, done.stderr
    assert last_line(done).startswith("VERIFY FAILED (")
    assert not (out / "arguments").exists()


@pytest.mark.parametrize("extra", [{**CI_PUSH, **CI_GROUP, "GITHUB_REF": "refs/heads/feature/x", "PLATFORM_VERIFY_LEVEL": "quick"},
                                   {**CI_PUSH, **CI_GROUP, "GITHUB_REF": "refs/heads/develop", "PLATFORM_VERIFY_LEVEL": "full"},
                                   {"FORGEJO_ACTIONS": "true", "GITHUB_SHA": HEAD, **CI_GROUP, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/3/head", "PLATFORM_VERIFY_LEVEL": "full"}],
                         ids=["branch at the quick tier", "develop at the full tier", "pull request at the full tier"])
def test_the_tiers_of_a_run_pass_in_the_ci(tmp_path, extra):
    root, _ = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **extra)
    assert done.returncode == 0, done.stderr
    assert last_line(done).startswith(f"VERIFY PASSED (level {extra['PLATFORM_VERIFY_LEVEL']}, group greycat, code 0,")


# --- the groups of the continuous integration ---------------------------------------------------------------------------

def test_a_group_is_passed_whole_to_the_verification_and_said_in_the_final_line(tmp_path):
    """Each job of the continuous integration runs one group of verify.sh, whole: the final line gives the tier
    and the group."""
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_GROUP="bridge-debug",
                        FORGEJO_ACTIONS="true", GITHUB_SHA=HEAD, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/develop", GITHUB_JOB="verify-bridge-debug")
    assert done.returncode == 0, done.stderr
    assert (out / "arguments").read_text().split() == ["full", "--group", "bridge-debug"]
    assert last_line(done) == f"VERIFY PASSED (level full, group bridge-debug, code 0, commit {HEAD}, nonce none)"
    assert "--accept-partial" not in (out / "arguments").read_text()


def test_a_failing_group_ends_with_its_group_and_code(tmp_path):
    root, out = platform_repo(tmp_path, verifier_code=1)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_GROUP="greycat",
                        PLATFORM_VERIFY_LEVEL="quick")
    assert done.returncode == 1
    assert last_line(done) == f"VERIFY FAILED (level quick, group greycat, code 1, commit {HEAD}, nonce none)"


@pytest.mark.parametrize("group, tier, said", [
    ("not-a-group", "full", "unknown group 'not-a-group' at the full tier"),
    ("tools", "quick", "unknown group 'tools' at the quick tier"),
    ("Bridge", "full", "PLATFORM_VERIFY_GROUP must be a group name"),
    ("bridge; ls", "full", "PLATFORM_VERIFY_GROUP must be a group name"),
    ("--accept-partial", "full", "PLATFORM_VERIFY_GROUP must be a group name"),
], ids=["unknown", "no step at the quick tier", "capital letter", "command", "option"])
def test_an_unknown_group_fails_before_the_installation(tmp_path, group, tier, said):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_GROUP=group, PLATFORM_VERIFY_LEVEL=tier)
    assert done.returncode == 1 and said in done.stderr, done.stderr
    assert "; ls" not in done.stdout + done.stderr and "Bridge" not in done.stdout + done.stderr
    assert last_line(done).startswith(f"VERIFY FAILED (level {tier}, group ")
    assert "installing" not in done.stdout and not (out / "arguments").exists()


@pytest.mark.parametrize("setting", ["PLATFORM_VERIFY_STEP", "PLATFORM_VERIFY_FROM"])
def test_a_group_does_not_go_with_a_reduction(tmp_path, setting):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_GROUP="bridge", **{setting: "bridge"})
    assert done.returncode == 1 and "PLATFORM_VERIFY_GROUP cannot be combined with" in done.stderr, done.stderr
    assert not (out / "arguments").exists()


# --- the group of a job is the one the job names ------------------------------------------------------------------------

@pytest.mark.parametrize("group, job", [("other", "verify-tools"), ("", "verify-tools"),
                                        ("bridge", "verify-bridge-debug"), ("bridge", None)],
                         ids=["other in the tools job", "empty group", "prefix of another group", "no job id"])
def test_the_group_of_a_job_must_be_the_one_its_id_names(tmp_path, group, job):
    """PLATFORM_VERIFY_GROUP=other set for the eight jobs would run other eight times, run green. In the continuous
    integration, the group must be the one the job id names, or everything stops before the installation."""
    root, out = platform_repo(tmp_path)
    extra = {**CI_PUSH, "GITHUB_REF": "refs/heads/develop", "PLATFORM_VERIFY_GROUP": group}
    if job:
        extra["GITHUB_JOB"] = job
    done = run_platform(root, platform_tools(tmp_path), tmp_path, **extra)
    said = "PLATFORM_VERIFY_GROUP is missing" if not group else f"group {group} is not the one the job id names"
    assert done.returncode == 1 and said in done.stderr, done.stderr
    assert last_line(done).startswith("VERIFY FAILED (level full,")
    assert "installing" not in done.stdout and not (out / "arguments").exists()


def test_outside_the_ci_a_group_needs_no_job_name(tmp_path):
    root, out = platform_repo(tmp_path)
    done = run_platform(root, platform_tools(tmp_path), tmp_path, PLATFORM_VERIFY_GROUP="other", GITHUB_JOB="verify-tools")
    assert done.returncode == 0, done.stderr
    assert (out / "arguments").read_text().split() == ["full", "--group", "other"]


@pytest.mark.parametrize("found", [None, "d" * 40], ids=["pinned revision", "other revision"])
def test_the_w3c_suites_are_fetched_at_their_pinned_revision(tmp_path, found):
    """The expected conformance reports hold for one revision of the suites: fetch_suites.sh, which both the platform
    and a workstation run, checks that revision out, and fails if the suites end at another one."""
    script = HERE.parent.parent / "extensions" / "sparql" / "w3c-conformance" / "fetch_suites.sh"
    revision = re.search(r"^REVISION=(\S+)$", script.read_text(), re.M).group(1)
    folder = tmp_path / "w3c-conformance"
    folder.mkdir()
    shutil.copy(script, folder / script.name)
    tools = tmp_path / "tools"
    system_path(tools / "system", fakes=("git",))
    write_tool(tools, "git", f'echo "$*" >> {tmp_path / "git.txt"}\n'
               f'case "$*" in clone*) mkdir -p "${{@: -1}}" ;; *"rev-parse HEAD") echo {found or revision} ;; esac\n')
    done = subprocess.run(["bash", str(folder / script.name)], env={"PATH": f"{tools}:{tools / 'system'}", "HOME": str(tmp_path)},
                          capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "git.txt").read_text()
    assert f"fetch -q --depth 1 origin {revision}" in calls and f"checkout -q {revision}" in calls
    if found:
        assert done.returncode == 1 and f"not at revision {revision}" in done.stderr
    else:
        assert done.returncode == 0, done.stderr


def test_every_git_call_to_a_remote_gives_up_when_it_stalls():
    """A git server that stops answering would hold a job until its timeout (15 or 60 minutes), and a workstation for
    ever: each script that talks to a remote sets git's low-speed bound, 1 KiB per second for 60 s."""
    root = HERE.parent.parent
    bound = "GIT_HTTP_LOW_SPEED_LIMIT=1024 GIT_HTTP_LOW_SPEED_TIME=60"
    for script in ("scripts/ci/leak_scan.sh", "extensions/sparql/w3c-conformance/fetch_suites.sh"):
        assert f"export {bound}\n" in (root / script).read_text(), script
    # the checkout of every workflow job: its clone and its fetch carry the same bound, in the step's environment
    for workflow in ("ci.yml", "leak-scan-schedule.yml"):
        steps = (root / ".forgejo" / "workflows" / workflow).read_text().split("- name: ")
        talking = [text for text in steps if "git clone" in text or "fetch --quiet" in text]
        assert talking, workflow
        for text in talking:
            assert 'GIT_HTTP_LOW_SPEED_LIMIT: "1024"' in text and 'GIT_HTTP_LOW_SPEED_TIME: "60"' in text, (workflow, text.splitlines()[0])
