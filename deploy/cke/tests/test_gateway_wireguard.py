"""Tests of scripts/gateway_wireguard.sh: its settings are checked before any call to the platform; it then sets the
configuration of the gateway with a fake kubectl and a fake Network Group API (conftest.py).

Every token, key and kubeconfig here is a fake test value, not a secret.
"""

import base64
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

from conftest import KUBECONFIG, NG, ORG, SECRET, TOKEN

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "gateway_wireguard.sh"
spec = importlib.util.spec_from_file_location("cke", ROOT / "scripts" / "cke.py")
cke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cke)

# network and peer of the tests: the settings of an installation are never written in the repository
FULL = {"GATEWAY_ORGANISATION": ORG, "GATEWAY_NETWORK": NG, "GATEWAY_PEER": "test-gateway",
        "KUBECONFIG_CONTENT": KUBECONFIG, "CLEVER_TOKEN": TOKEN, "CLEVER_SECRET": SECRET}


def run(kube, **settings):
    """Runs the script with the fake kubectl and the fake API, and the settings given (None: left out)."""
    env = {k: v for k, v in {**os.environ, **settings}.items() if v is not None}
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)


def run_full(kube, **settings):
    return run(kube, **{**FULL, **settings})


def secret(kube):
    """The private key and the configuration of the Secret gateway-wireguard."""
    return (base64.b64decode((kube.dir / "secret-key").read_text()).decode(), (kube.dir / "wg0.conf").read_text())


def annotation(call):
    return json.loads(call["argv"][-1])["spec"]["template"]["metadata"]["annotations"]["gateway/configuration"]


# --- Settings, checked before any call ------------------------------------------------------------------------------

def test_without_organisation_the_script_stops_before_any_call(kube, api):
    result = run_full(kube, GATEWAY_ORGANISATION=None)
    assert result.returncode == 2 and "GATEWAY_ORGANISATION" in result.stderr
    assert kube.calls() == [] and api.requests == []


def test_an_organisation_of_the_wrong_form_is_refused(kube, api):
    for value in ("", "app_123", "orga", " orga_1"):
        result = run_full(kube, GATEWAY_ORGANISATION=value)
        assert result.returncode == 2, value
    assert kube.calls() == [] and api.requests == []


def test_network_and_peer_are_required_before_any_call(kube, api):
    for missing in ("GATEWAY_NETWORK", "GATEWAY_PEER"):
        for value in (None, ""):
            result = run_full(kube, **{missing: value})
            assert result.returncode == 2, (missing, value)
            assert f"{missing} is required" in result.stderr
    assert kube.calls() == [] and api.requests == []


def test_network_and_peer_of_the_wrong_form_are_refused(kube, api):
    for missing in ("GATEWAY_NETWORK", "GATEWAY_PEER"):
        for value in ("a b", "-x", "a;b", "a/b", "$(id)", "é"):
            result = run_full(kube, **{missing: value})
            assert result.returncode == 2, (missing, value)
            assert missing in result.stderr
    assert kube.calls() == [] and api.requests == []


def test_a_wrong_namespace_is_refused(kube, api):
    for value in ("Greycat", "-n", "a b", "a_b"):
        result = run_full(kube, GATEWAY_NAMESPACE=value)
        assert result.returncode == 2 and "GATEWAY_NAMESPACE" in result.stderr, value
    assert kube.calls() == [] and api.requests == []


def test_a_wrong_port_is_refused_before_any_call(kube, api):
    for value in ("abc", "070000", "65536"):
        result = run_full(kube, GATEWAY_PORT=value)
        assert result.returncode != 0 and "GATEWAY_PORT" in result.stderr, value
    assert kube.calls() == [] and api.requests == []


def test_a_wrong_mtu_is_refused_before_any_call(kube, api):
    for value in ("abc", "0", "100", "99999", "1280 "):
        result = run_full(kube, GATEWAY_MTU=value)
        assert result.returncode == 2 and "GATEWAY_MTU" in result.stderr, value
    assert kube.calls() == [] and api.requests == []


def test_without_kubeconfig_the_script_stops_before_any_call(kube, api):
    result = run_full(kube, KUBECONFIG_CONTENT="")
    assert result.returncode == 2 and "KUBECONFIG_CONTENT" in result.stderr
    assert kube.calls() == [] and api.requests == []


def test_the_script_names_no_organisation_network_nor_peer():
    text = SCRIPT.read_text()
    assert not re.search(r"orga_[0-9a-f]{8}-", text)
    assert not re.search(r"ng_[0-9a-f]", text)


# --- Configuration --------------------------------------------------------------------------------------------------

def test_a_first_run_creates_the_peer_and_sets_its_configuration(kube, api):
    result = run_full(kube)
    assert result.returncode == 0, result.stderr
    assert "configuration set: 1 peer(s)" in result.stdout
    key, config = secret(kube)
    assert [p["publicKey"] for p in api.peers] == [cke.public_key(key)]
    assert [p["label"] for p in api.peers] == ["test-gateway"]
    assert f"PrivateKey = {key}\n" in config and "<%PrivateKey%>" not in config
    # the MTU and the listen port once, under [Interface], in place of the port that the platform gave
    interface = config.split("[Peer]")[0]
    assert interface.startswith("[Interface]\nMTU = 1280\nListenPort = 50500\n")
    assert config.count("ListenPort") == 1 and config.count("MTU") == 1 and "12345" not in config
    assert "[Peer]\nPublicKey = test-public-key-of-a-member" in config
    calls = kube.calls()
    assert calls[-1]["argv"][2:7] == ["-n", "greycat", "patch", "deployment", "gateway-wireguard"]
    assert all(c["config"] == KUBECONFIG and c["mode"] == 0o600 for c in calls)


def test_the_key_is_never_on_a_command_line_nor_printed(kube, api):
    result = run_full(kube)
    assert result.returncode == 0, result.stderr
    key, _ = secret(kube)
    seen = (kube.dir / "ps.txt").read_text()
    for value in (key, TOKEN, SECRET, "test-kubeconfig-4567"):
        assert value not in seen
        assert all(value not in " ".join(c["argv"]) for c in kube.calls())
        assert value not in result.stdout + result.stderr


def test_a_second_run_keeps_the_peer_its_key_and_restarts_only_on_a_change(kube, api):
    run_full(kube)
    key, _ = secret(kube)
    first = annotation(kube.calls()[-1])
    api.requests.clear()
    assert run_full(kube).returncode == 0
    assert annotation(kube.calls()[-1]) == first
    assert run_full(kube, GATEWAY_PORT="50999", GATEWAY_MTU="1400").returncode == 0
    assert annotation(kube.calls()[-1]) != first
    assert [r["method"] for r in api.requests if r["method"] != "GET"] == [] and len(api.peers) == 1
    assert secret(kube)[0] == key
    assert "MTU = 1400\nListenPort = 50999" in secret(kube)[1]


def test_a_lost_key_creates_the_peer_again(kube, api):
    run_full(kube)
    old = dict(api.peers[0])
    (kube.dir / "secret-key").unlink()
    assert run_full(kube).returncode == 0
    key, _ = secret(kube)
    assert [p["id"] for p in api.peers] == ["peer-2"] and api.peers[0]["publicKey"] == cke.public_key(key)
    assert old["parentMember"] not in [m["id"] for m in api.members]


def test_a_group_without_other_members_is_set_all_the_same(kube, api):
    """A group that the module has just created has no member yet: the configuration, without [Peer], is set, and the
    members that join later reach it at the next run."""
    api.config = "[Interface]\nPrivateKey = <%PrivateKey%>\nAddress = ADDRESS/16\n"
    result = run_full(kube)
    assert result.returncode == 0, result.stderr
    assert "configuration set: 0 peer(s)" in result.stdout
    assert "[Peer]" not in secret(kube)[1]


def test_a_configuration_without_key_slot_stops(kube, api):
    api.config = "[Interface]\nAddress = ADDRESS/16\n[Peer]\nPublicKey = x\n"
    result = run_full(kube)
    assert result.returncode == 1 and "without a private key" in result.stderr
    assert not (kube.dir / "wg0.conf").exists()


def test_a_gateway_that_cannot_restart_is_a_failure(kube, api):
    (kube.dir / "patch-fails").touch()
    result = run_full(kube)
    assert result.returncode == 1 and "could not be restarted" in result.stderr
    assert "configuration set:" not in result.stdout
    assert "patch" in kube.calls()[-1]["argv"]


def test_a_failure_of_the_platform_stops_before_the_secret(kube, api):
    api.peer_fails = True
    result = run_full(kube)
    assert result.returncode == 1 and "HTTP 500" in result.stderr
    assert not (kube.dir / "wg0.conf").exists()


# --- Late members ---------------------------------------------------------------------------------------------------

LOADER = "app_00000000-0000-0000-0000-000000000012"


def test_a_late_member_in_the_group_is_in_the_configuration(kube, api):
    api.peers.append({"id": "peer-of-loader", "label": "instance", "publicKey": "test-key", "parentMember": LOADER})
    result = run_full(kube, LATE_MEMBERS=LOADER)
    assert result.returncode == 0, result.stderr
    assert f"{LOADER} has a peer in {NG}" in result.stdout
    assert (kube.dir / "wg0.conf").exists()


def test_a_late_member_that_never_joins_stops_before_any_change(kube, api):
    result = run_full(kube, LATE_MEMBERS=LOADER, LATE_MEMBERS_WAIT_SECONDS="1")
    assert result.returncode == 1 and "run tofu apply again" in result.stderr
    assert kube.calls() == [] and [r for r in api.requests if r["method"] != "GET"] == []
