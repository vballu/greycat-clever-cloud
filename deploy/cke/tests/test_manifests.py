"""Tests of the shell that the containers of k8s/greycat.yaml and k8s/gateway.yaml run, taken from the templates with
the package installation of kubernetes.tf, and run here with stand-ins for the system tools. Absolute paths of the
container (/app, /work, /config, /etc) are moved to a temporary folder by the stand-ins, never touched on this machine.

Every token, key and kubeconfig here is a fake test value, not a secret.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

from conftest import KUBECONFIG, NG, ORG, SECRET, TOKEN

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")
APT_INSTALL = re.search(r'^  apt_install = "(.*)"$', (ROOT / "kubernetes.tf").read_text(), re.MULTILINE).group(1)


def container_script(template, container):
    """The script of args of the container, as the template renders it."""
    text = (ROOT / "k8s" / template).read_text()
    start = text.index(f"- name: {container}\n")
    found = re.compile(r"^( +)args:\n +- \|\n((?:\1    .*\n)+)", re.MULTILINE).search(text, start)
    lines = found.group(2).splitlines()
    indent = len(lines[0]) - len(lines[0].lstrip())
    script = "\n".join(line[indent:] for line in lines).replace("${apt_install}", APT_INSTALL) + "\n"
    assert "${" not in script and "%{" not in script, script
    return script


def stand_ins(tmp_path, tools):
    """A bin folder of stand-ins, {name: body}, each logging its name and arguments to tmp/log first."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in tools.items():
        (bin_dir / name).write_text(f'#!{BASH}\necho "{name} $*" >> "{tmp_path}/log"\n{body}\n')
        (bin_dir / name).chmod(0o755)
    return bin_dir


# Absolute paths of the container, moved under $MOVED: shell functions take the place of the builtins and tools that
# the scripts give them to. No mapfile: the bash of macOS (3.2) has none.
MOVE_PATHS = r'''
moved() { MOVED_ARGS=(); local a; for a in "$@"; do case "$a" in /*) MOVED_ARGS+=("$MOVED$a") ;; *) MOVED_ARGS+=("$a") ;; esac; done; }
mkdir() { moved "$@"; command mkdir "${MOVED_ARGS[@]}"; }
cd() { moved "$1"; builtin cd "${MOVED_ARGS[0]}"; }
cp() { moved "$@"; command cp "${MOVED_ARGS[@]}"; }
'''


def run_script(tmp_path, script, bin_dir, **env):
    full = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "MOVED": str(tmp_path), **env}
    return subprocess.run([BASH, "-c", MOVE_PATHS + script], env=full, capture_output=True, text=True, timeout=30)


def log(tmp_path):
    path = tmp_path / "log"
    return path.read_text().splitlines() if path.exists() else []


# --- GreyCat ----------------------------------------------------------------------------------------------------------

def assembled(tmp_path, build="exit 0"):
    scripts = tmp_path / "work" / "assembled" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "build.sh").write_text(f'#!{BASH}\necho "build $PWD" >> "{tmp_path}/log"\n{build}\n')
    (scripts / "run.sh").write_text(f'#!{BASH}\necho "run $PWD" >> "{tmp_path}/log"\n')
    for script in scripts.iterdir():
        script.chmod(0o755)


def test_greycat_installs_its_packages_builds_a_copy_of_the_server_folder_then_hands_over_to_the_launcher(tmp_path):
    assembled(tmp_path)
    bin_dir = stand_ins(tmp_path, {"timeout": 'shift; exec "$@"', "apt-get": ""})
    result = run_script(tmp_path, container_script("greycat.yaml", "greycat"), bin_dir)
    assert result.returncode == 0, result.stderr
    assert log(tmp_path) == [
        "timeout 600 apt-get update -q", "apt-get update -q",
        "timeout 600 apt-get install -y -q --no-install-recommends curl unzip ca-certificates procps jq",
        "apt-get install -y -q --no-install-recommends curl unzip ca-certificates procps jq",
        f"build {tmp_path}/app", f"run {tmp_path}/app",
    ]
    # the build runs on a copy: the assembled folder stays clean for a restart in the same pod
    assert (tmp_path / "app" / "scripts" / "run.sh").exists()


def test_a_failed_build_never_starts_the_launcher(tmp_path):
    assembled(tmp_path, build="exit 3")
    bin_dir = stand_ins(tmp_path, {"timeout": 'shift; exec "$@"', "apt-get": ""})
    result = run_script(tmp_path, container_script("greycat.yaml", "greycat"), bin_dir)
    assert result.returncode == 3
    assert not [line for line in log(tmp_path) if line.startswith("run ")]


def test_failed_packages_stop_the_start_before_the_build(tmp_path):
    assembled(tmp_path)
    bin_dir = stand_ins(tmp_path, {"timeout": 'shift; exec "$@"', "apt-get": "exit 100"})
    result = run_script(tmp_path, container_script("greycat.yaml", "greycat"), bin_dir)
    assert result.returncode == 100
    assert not [line for line in log(tmp_path) if line.startswith(("build ", "run "))]


def test_the_init_container_installs_git_then_runs_the_fetch_script(tmp_path):
    bin_dir = stand_ins(tmp_path, {"timeout": 'shift; exec "$@"', "apt-get": "", "bash": ""})
    result = run_script(tmp_path, container_script("greycat.yaml", "fetch"), bin_dir)
    assert result.returncode == 0, result.stderr
    assert log(tmp_path)[-2:] == ["apt-get install -y -q --no-install-recommends git ca-certificates",
                                  "bash /fetch/fetch.sh"]


# --- Gateway ----------------------------------------------------------------------------------------------------------

GATEWAY_TOOLS = {
    "timeout": 'shift; exec "$@"',
    "apt-get": "",
    # install -m 600 SOURCE TARGET, its paths moved
    "install": 'cp "$MOVED$3" "$MOVED$4"',
    # wg-quick up wg0: the interface takes the configuration that install put in place
    "wg-quick": 'cat "$MOVED/etc/wireguard/$2.conf" >> "$MOVED/interface"',
    "ip": 'echo "5: wg0    inet 10.105.0.7/16 scope global wg0"',
    "socat": "",
}


def test_the_gateway_keeps_its_packet_size_and_its_relay(tmp_path, kube, api):
    """The configuration that scripts/gateway_wireguard.sh writes, with its MTU and its listen port, is the one the
    interface comes up with, and port 8080 of its address in the group goes to the Service greycat."""
    settings = {"GATEWAY_ORGANISATION": ORG, "GATEWAY_NETWORK": NG, "GATEWAY_PEER": "test-gateway",
                "GATEWAY_MTU": "1300", "KUBECONFIG_CONTENT": KUBECONFIG, "CLEVER_TOKEN": TOKEN, "CLEVER_SECRET": SECRET}
    sync = subprocess.run([BASH, str(ROOT / "scripts" / "gateway_wireguard.sh")], env={**os.environ, **settings},
                          capture_output=True, text=True, timeout=30)
    assert sync.returncode == 0, sync.stderr
    pod = tmp_path / "pod"
    (pod / "config").mkdir(parents=True)
    (pod / "etc" / "wireguard").mkdir(parents=True)
    shutil.copy(kube.dir / "wg0.conf", pod / "config" / "wg0.conf")

    result = run_script(pod, container_script("gateway.yaml", "gateway"), stand_ins(pod, GATEWAY_TOOLS))
    assert result.returncode == 0, result.stderr
    interface = (pod / "interface").read_text()
    assert interface.startswith("[Interface]\nMTU = 1300\nListenPort = 50500\n")
    assert "install -m 600 /config/wg0.conf /etc/wireguard/wg0.conf" in log(pod)
    assert log(pod)[-1] == "socat TCP-LISTEN:8080,bind=10.105.0.7,fork,reuseaddr TCP:greycat:8080"


def test_a_gateway_that_cannot_bring_its_interface_up_never_relays(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "etc" / "wireguard").mkdir(parents=True)
    (tmp_path / "config" / "wg0.conf").write_text("[Interface]\n")
    tools = {**GATEWAY_TOOLS, "wg-quick": "exit 1"}
    result = run_script(tmp_path, container_script("gateway.yaml", "gateway"), stand_ins(tmp_path, tools))
    assert result.returncode == 1
    assert not [line for line in log(tmp_path) if line.startswith("socat ")]
