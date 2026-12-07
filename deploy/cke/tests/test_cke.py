"""Tests of scripts/cke.py: kubectl steps against a fake kubectl, Network Group steps against a fake Network Group API
served on this machine (conftest.py). Nothing reaches a cluster or Clever Cloud.

Every token, key and kubeconfig here is a fake test value, not a secret.
"""

import base64
import importlib.util
import json
import os
import stat
import subprocess
import sys
import urllib.parse
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import CONFIG, KUBECONFIG, NG, ORG, SECRET, TOKEN

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "cke.py"
spec = importlib.util.spec_from_file_location("cke", SCRIPT)
cke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cke)

NO_WAIT = {"sleep": lambda seconds: None}
MANIFEST = "apiVersion: v1\nkind: Namespace\nmetadata: {name: greycat}\n"


def no_secret_on_command_lines(calls, *secrets):
    for call in calls:
        for secret in secrets:
            assert secret not in " ".join(call["argv"])


PRIVATE = "UEcttzuR2WlmD5FUvq3A3UueCxolWNW++x/p65WgOEo="  # a WireGuard key: fake local test value (gitleaks:allow)


# --- Keys -------------------------------------------------------------------------------------------------------------

def test_x25519_matches_rfc_7748():
    alice = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
    bob = bytes.fromhex("5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb")
    assert cke.x25519(alice, (9).to_bytes(32, "little")).hex() == "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
    shared = "4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742"
    assert cke.x25519(alice, cke.x25519(bob, (9).to_bytes(32, "little"))).hex() == shared
    assert cke.x25519(bob, cke.x25519(alice, (9).to_bytes(32, "little"))).hex() == shared


def test_a_new_private_key_is_a_clamped_wireguard_key():
    key = base64.b64decode(cke.new_private_key())
    assert len(key) == 32 and key[0] & 7 == 0 and key[31] & 128 == 0 and key[31] & 64
    assert cke.new_private_key() != cke.new_private_key()


# --- apply and delete-namespace ---------------------------------------------------------------------------------------

def apply_env(**changes):
    env = {"KUBECONFIG_CONTENT": KUBECONFIG, "MANIFEST": MANIFEST, "NAMESPACE": "greycat", "VOLUME_SIZE": "20Gi",
           "ROLLOUT_SECONDS": "0", **changes}
    return {k: v for k, v in env.items() if v is not None}


def test_apply_sends_the_manifest_on_stdin_with_a_private_kubeconfig_file(kube):
    manifest = "apiVersion: v1\nkind: Secret\nstringData: {P: pw-0}\n"
    cke.apply(apply_env(MANIFEST=manifest), **NO_WAIT)
    calls = kube.calls()
    assert [c["argv"][2:] for c in calls] == [
        ["get", "--raw", "/readyz", "--request-timeout=10s"],
        ["-n", "greycat", "get", "persistentvolumeclaim", "greycat-store", "--ignore-not-found", "-o",
         "jsonpath={.spec.resources.requests.storage}"],
        ["apply", "-f", "-"],
    ]
    assert calls[2]["stdin"] == manifest
    assert all(c["config"] == KUBECONFIG and c["mode"] == 0o600 for c in calls)
    assert not os.path.exists(calls[0]["argv"][1])
    no_secret_on_command_lines(calls, "pw-0", "test-kubeconfig-4567")


def test_apply_stops_when_the_api_never_answers(kube):
    (kube.dir / "not-ready").touch()
    with pytest.raises(cke.CkeError, match="does not answer"):
        with cke.kubeconfig({"KUBECONFIG_CONTENT": KUBECONFIG}) as config:
            cke.wait_api(config, seconds=0, **NO_WAIT)
    assert all(c["argv"][2:4] == ["get", "--raw"] for c in kube.calls())


def test_apply_without_kubeconfig_stops_before_kubectl(kube):
    with pytest.raises(cke.CkeError, match="KUBECONFIG_CONTENT is not set"):
        cke.apply(apply_env(KUBECONFIG_CONTENT=None), **NO_WAIT)
    assert kube.calls() == []


@pytest.mark.parametrize("changes, name", [({"NAMESPACE": "a_b"}, "NAMESPACE"), ({"VOLUME_SIZE": None}, "VOLUME_SIZE"),
                                           ({"ROLLOUT_SECONDS": "-1"}, "ROLLOUT_SECONDS")])
def test_wrong_apply_settings_stop_before_kubectl(kube, changes, name):
    with pytest.raises(cke.CkeError, match=name):
        cke.apply(apply_env(**changes), **NO_WAIT)
    assert kube.calls() == []


def test_delete_namespace_waits_for_the_deletion(kube):
    cke.delete_namespace({"KUBECONFIG_CONTENT": KUBECONFIG, "NAMESPACE": "greycat"}, **NO_WAIT)
    assert kube.calls()[-1]["argv"][2:] == ["delete", "namespace", "greycat", "--ignore-not-found", "--wait=true",
                                            "--timeout=600s"]


def test_a_wrong_namespace_is_refused_before_kubectl(kube):
    for value in ("Greycat", "-n", "a b", ""):
        with pytest.raises(cke.CkeError, match="NAMESPACE"):
            cke.delete_namespace({"KUBECONFIG_CONTENT": KUBECONFIG, "NAMESPACE": value}, **NO_WAIT)
    assert kube.calls() == []


def test_apply_waits_until_greycat_is_ready(kube):
    cke.apply(apply_env(ROLLOUT_SECONDS="1800"), **NO_WAIT)
    assert kube.calls()[-1]["argv"][2:] == ["-n", "greycat", "rollout", "status", "statefulset/greycat",
                                            "--timeout=30s"]


def ticking(step=1000):
    """A clock that moves step seconds at each reading: a wait of 1800 s ends after one round."""
    now = [0]

    def clock():
        now[0] += step
        return now[0]
    return clock


def test_a_greycat_that_never_starts_fails_the_apply_with_its_last_lines(kube):
    (kube.dir / "never-ready").touch()
    with pytest.raises(cke.CkeError, match="not ready after 1800 s") as failure:
        cke.apply(apply_env(ROLLOUT_SECONDS="1800"),
                  clock=ticking(), **NO_WAIT)
    assert "test-last-line-of-the-pod now" in str(failure.value)
    assert kube.calls()[-1]["argv"][2:5] == ["-n", "greycat", "logs"]


def pod(revision, **container):
    status = {"name": "greycat", "restartCount": 0, "state": {"running": {}}, **container}
    return json.dumps({"metadata": {"labels": {"controller-revision-hash": revision}},
                       "status": {"initContainerStatuses": [{"name": "fetch", "restartCount": 0,
                                                             "state": {"terminated": {"exitCode": 0}}}],
                                  "containerStatuses": [status]}})


@pytest.mark.parametrize("container", [
    {"restartCount": 1, "lastState": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}},
    {"restartCount": 3, "state": {"waiting": {"reason": "CrashLoopBackOff"}},
     "lastState": {"terminated": {"exitCode": 1}}},
])
def test_a_container_that_stops_with_an_error_fails_the_apply_at_once(kube, container):
    (kube.dir / "never-ready").touch()
    (kube.dir / "pod.json").write_text(pod("test-revision-2", **container))
    with pytest.raises(cke.CkeError, match="the container greycat of greycat-0 stopped with an error") as failure:
        cke.apply(apply_env(ROLLOUT_SECONDS="3600"),
                  clock=ticking(step=1), **NO_WAIT)
    assert "test-last-line-of-the-pod before it stopped" in str(failure.value)
    assert [c["argv"][4] for c in kube.calls()].count("rollout") == 1
    assert kube.calls()[-1]["argv"][2:] == ["-n", "greycat", "logs", "pod/greycat-0", "-c", "greycat", "--previous",
                                            "--tail=40"]


def test_a_failing_init_container_fails_the_apply_at_once(kube):
    (kube.dir / "never-ready").touch()
    document = json.loads(pod("test-revision-2"))
    document["status"]["initContainerStatuses"][0] = {"name": "fetch", "restartCount": 2,
                                                      "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
    (kube.dir / "pod.json").write_text(json.dumps(document))
    with pytest.raises(cke.CkeError, match="the container fetch of greycat-0"):
        cke.apply(apply_env(ROLLOUT_SECONDS="3600"),
                  clock=ticking(step=1), **NO_WAIT)


@pytest.mark.parametrize("revision, container", [
    # the pod of the earlier revision, on its way out, crashed: the new one is not judged by it
    ("test-revision-1", {"restartCount": 1, "lastState": {"terminated": {"exitCode": 137}}}),
    # a container that ended cleanly and restarted is not an error
    ("test-revision-2", {"restartCount": 1, "lastState": {"terminated": {"exitCode": 0}}}),
])
def test_other_restarts_wait_the_whole_bound(kube, revision, container):
    (kube.dir / "never-ready").touch()
    (kube.dir / "pod.json").write_text(pod(revision, **container))
    with pytest.raises(cke.CkeError, match="not ready after 1800 s"):
        cke.apply(apply_env(ROLLOUT_SECONDS="1800"),
                  clock=ticking(step=100), **NO_WAIT)
    assert [c["argv"][4] for c in kube.calls()].count("rollout") > 1


@pytest.mark.parametrize("quantity, value", [
    ("20Gi", 20 * 2 ** 30), ("1.5Gi", 3 * 2 ** 29), ("20G", 20 * 10 ** 9), ("21474836480", 21474836480),
    ("500Mi", 500 * 2 ** 20), ("1Ti", 2 ** 40), ("2Pi", 2 ** 51), ("1Ei", 2 ** 60), ("3k", 3000), ("2M", 2 * 10 ** 6),
    ("1T", 10 ** 12), ("1P", 10 ** 15), ("1E", 10 ** 18), ("1e3", 1000), ("5E2", 500), ("500m", Decimal("0.5")),
    (".5Gi", 2 ** 29), ("abc", None), ("20GB", None), ("", None),
])
def test_kubernetes_quantities_are_read(quantity, value):
    assert cke.quantity_bytes(quantity) == value


def test_without_a_wait_the_apply_ends_after_kubectl_apply(kube):
    (kube.dir / "never-ready").touch()
    cke.apply(apply_env(), **NO_WAIT)
    assert [c["argv"][2:5] for c in kube.calls()][-1] == ["apply", "-f", "-"]


@pytest.mark.parametrize("current, wanted, refused", [
    ("20Gi", "10Gi", True), ("21474836480", "19Gi", True), ("20Gi", "20Gi", False), ("20Gi", "50Gi", False),
    ("", "10Gi", False), ("1.5Gi", "1Gi", True), ("20G", "19Gi", False), ("20G", "18Gi", True),
    ("20 gigabytes", "1Gi", False),
])
def test_a_smaller_volume_is_refused_before_anything_is_applied(kube, current, wanted, refused):
    (kube.dir / "volume-size").write_text(current)
    env = apply_env(VOLUME_SIZE=wanted)
    if refused:
        with pytest.raises(cke.CkeError, match="never shrinks"):
            cke.apply(env, **NO_WAIT)
        assert all(c["argv"][2] != "apply" for c in kube.calls())
    else:
        cke.apply(env, **NO_WAIT)
        assert [c["argv"][2] for c in kube.calls()][-1] == "apply"


# --- gateway-config and gateway-wait (the steps of scripts/gateway_wireguard.sh) -------------------------------------

def config_env(public=None, **changes):
    env = {"CLEVER_TOKEN": TOKEN, "CLEVER_SECRET": SECRET, "ORGANISATION": ORG, "NETWORK_GROUP": NG,
           "PEER_NAME": "test-gateway", "PUBLIC_KEY": public or cke.public_key(PRIVATE),
           "CLEVER_API": os.environ.get("CLEVER_API", "http://127.0.0.1:9"), **changes}
    return {k: v for k, v in env.items() if v is not None}


def test_a_missing_peer_is_created_with_its_parent_member_and_its_configuration_printed(api):
    config = cke.gateway_config(config_env(), **NO_WAIT)
    posts = [r for r in api.requests if r["method"] == "POST"]
    assert [r["path"].rsplit("/", 1)[1] for r in posts] == ["members", "external-peers"]
    member = posts[0]["body"]
    assert member["kind"] == "EXTERNAL" and member["id"].startswith("external_")
    assert member["domainName"] == f"{member['id']}.m.{NG}.cc-ng.cloud"
    assert posts[1]["body"] == {"peerRole": "CLIENT", "publicKey": cke.public_key(PRIVATE), "label": "test-gateway",
                                "parentMember": member["id"]}
    signature = urllib.parse.quote(f"{cke.stack.CLEVER_TOOLS_CONSUMER[1]}&{SECRET}", safe="")
    assert all(r["auth"].startswith("OAuth ") and f'oauth_token="{TOKEN}"' in r["auth"]
               and f'oauth_signature="{signature}"' in r["auth"] for r in api.requests)
    assert config == CONFIG.replace("ADDRESS", "10.105.0.1")


def test_a_peer_with_the_key_is_kept(api):
    cke.gateway_config(config_env(), **NO_WAIT)
    api.requests.clear()
    cke.gateway_config(config_env(), **NO_WAIT)
    assert [r["method"] for r in api.requests if r["method"] != "GET"] == [] and len(api.peers) == 1


def test_a_peer_with_another_key_is_created_again(api):
    cke.gateway_config(config_env(), **NO_WAIT)
    old = dict(api.peers[0])
    other = cke.public_key(cke.new_private_key())
    cke.gateway_config(config_env(public=other), **NO_WAIT)
    deletes = [r["path"] for r in api.requests if r["method"] == "DELETE"]
    assert deletes[0].endswith(f"/external-peers/{old['id']}") and deletes[1].endswith(f"/members/{old['parentMember']}")
    assert [(p["id"], p["publicKey"]) for p in api.peers] == [("peer-2", other)]
    assert old["parentMember"] not in [m["id"] for m in api.members]


def test_a_peer_that_cannot_be_created_leaves_no_parent_member(api):
    api.peer_fails = True
    with pytest.raises(cke.CkeError, match="HTTP 500"):
        cke.gateway_config(config_env(), **NO_WAIT)
    assert api.members == [] and api.peers == []
    assert [r["method"] for r in api.requests if r["method"] != "GET"] == ["POST", "POST", "DELETE"]


def test_two_peers_with_the_name_stop_before_any_change(api):
    api.peers += [{"id": "a", "label": "test-gateway"}, {"id": "b", "label": "test-gateway"}]
    with pytest.raises(cke.CkeError, match="2 peers"):
        cke.gateway_config(config_env(), **NO_WAIT)
    assert [r for r in api.requests if r["method"] != "GET"] == []


def test_a_redirect_is_refused_and_the_signature_stays_with_the_api(api):
    api.redirect = True
    with pytest.raises(cke.CkeError, match="HTTP 302"):
        cke.gateway_config(config_env(), **NO_WAIT)
    assert [r["path"] for r in api.requests if r["path"] == "/elsewhere"] == []


@pytest.mark.parametrize("address", ["http://api.clever-cloud.com", "https://api.example.test/path", "ftp://x",
                                     "http://127.0.0.1.example.test", "https://user@api.example.test"])
def test_an_api_address_that_is_not_https_is_refused_before_any_call(api, address):
    with pytest.raises(cke.CkeError, match="CLEVER_API"):
        cke.gateway_config(config_env(CLEVER_API=address), **NO_WAIT)
    assert api.requests == []


@pytest.mark.parametrize("changes, name", [
    ({"PEER_NAME": "a b"}, "PEER_NAME"), ({"PEER_NAME": "-x"}, "PEER_NAME"), ({"PEER_NAME": None}, "PEER_NAME"),
    ({"PUBLIC_KEY": "not-a-key"}, "PUBLIC_KEY"), ({"ORGANISATION": "app_1"}, "ORGANISATION"),
    ({"NETWORK_GROUP": "ng_1;x"}, "NETWORK_GROUP"), ({"CLEVER_TOKEN": None}, "CLEVER_TOKEN"),
    ({"CLEVER_SECRET": None}, "CLEVER_SECRET"),
])
def test_wrong_settings_stop_before_any_call(api, changes, name):
    with pytest.raises(cke.CkeError, match=name):
        cke.gateway_config(config_env(**changes), **NO_WAIT)
    assert api.requests == []


class Clock:
    """The clock of a wait: each sleep moves it on at once, and is recorded. `then(n)` runs after the n-th sleep."""

    def __init__(self, then=None):
        self.now, self.sleeps, self.then = 0.0, [], then

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.then:
            self.then(len(self.sleeps))


LOADER = "app_00000000-0000-0000-0000-000000000012"


def instance_peer(member, key="test-public-key-of-the-loader"):
    return {"id": f"peer-of-{member}", "label": "instance", "publicKey": key, "parentMember": member,
            "type": "CleverPeer"}


def test_the_wait_for_a_late_member_lasts_until_its_instance_has_a_peer(api, capsys):
    api.members.append({"id": LOADER, "label": "loader", "kind": "application"})

    def instance_starts(sleeps):
        if sleeps == 3:
            api.peers.append(instance_peer(LOADER))

    clock = Clock(then=instance_starts)
    cke.gateway_wait(config_env(LATE_MEMBERS=LOADER), sleep=clock.sleep, clock=clock)
    assert clock.sleeps == [10, 10, 10]
    out = capsys.readouterr().out
    assert f"waiting for {LOADER} to have a peer in {NG}, 600 s at most" in out
    assert f"{LOADER} has a peer in {NG} after 30 s" in out


def test_a_late_member_already_in_the_group_is_not_waited_for(api):
    api.peers.append(instance_peer(LOADER))
    clock = Clock()
    cke.gateway_wait(config_env(LATE_MEMBERS=f" {LOADER} ,"), sleep=clock.sleep, clock=clock)
    assert clock.sleeps == []


def test_a_peer_without_its_public_key_yet_is_waited_for(api):
    api.peers.append(instance_peer(LOADER, key=None))
    clock = Clock(then=lambda sleeps: api.peers[0].update(publicKey="test-key") if sleeps == 1 else None)
    cke.gateway_wait(config_env(LATE_MEMBERS=LOADER), sleep=clock.sleep, clock=clock)
    assert clock.sleeps == [10]


@pytest.mark.parametrize("seconds, sleeps", [("120", {10}), ("25", {10, 5})])
def test_a_late_member_that_never_joins_stops_at_the_bound(api, seconds, sleeps):
    other = "app_00000000-0000-0000-0000-000000000013"
    api.peers.append(instance_peer(other))
    clock = Clock()
    with pytest.raises(cke.CkeError,
                       match=rf"{LOADER} still has no peer in {NG} after {seconds} s: .*run tofu apply again"):
        cke.gateway_wait(config_env(LATE_MEMBERS=f"{other},{LOADER}", LATE_MEMBERS_WAIT_SECONDS=seconds),
                         sleep=clock.sleep, clock=clock)
    assert clock.now == int(seconds) and set(clock.sleeps) == sleeps
    assert [r for r in api.requests if r["method"] != "GET"] == []


@pytest.mark.parametrize("changes", [{"LATE_MEMBERS": "app_1;rm -rf"}, {"LATE_MEMBERS": LOADER,
                                                                         "LATE_MEMBERS_WAIT_SECONDS": "0"}])
def test_malformed_late_member_settings_stop_before_any_call(api, changes):
    with pytest.raises(cke.CkeError, match="LATE_MEMBERS"):
        cke.gateway_wait(config_env(**changes), **NO_WAIT)
    assert api.requests == []


def test_the_key_commands_never_take_the_key_on_their_command_line():
    new = subprocess.run([sys.executable, str(SCRIPT), "new-key"], capture_output=True, text=True, timeout=30)
    private = new.stdout.strip()
    public = subprocess.run([sys.executable, str(SCRIPT), "public-key"], input=private, capture_output=True, text=True,
                            timeout=30)
    assert new.returncode == 0 and public.returncode == 0
    assert public.stdout.strip() == cke.public_key(private)
    wrong = subprocess.run([sys.executable, str(SCRIPT), "public-key"], input="not-a-key", capture_output=True,
                           text=True, timeout=30)
    assert wrong.returncode == 1 and "not a WireGuard key" in wrong.stderr and "not-a-key" not in wrong.stderr


# --- gateway-remove and gateway-address -------------------------------------------------------------------------------

def remove_env(**changes):
    env = {"CLEVER_TOKEN": TOKEN, "CLEVER_SECRET": SECRET, "ORGANISATION": ORG, "NETWORK_GROUP": NG,
           "PEER_NAME": "test-gateway", "NAMESPACE": "greycat", "KUBECONFIG_CONTENT": KUBECONFIG,
           "CLEVER_API": os.environ.get("CLEVER_API", "http://127.0.0.1:9"), **changes}
    return {k: v for k, v in env.items() if v is not None}


def test_remove_deletes_the_peer_its_member_and_the_gateway_objects(kube, api):
    cke.gateway_config(config_env(), **NO_WAIT)
    cke.gateway_remove(remove_env(), **NO_WAIT)
    assert api.peers == [] and api.members == []
    assert kube.calls()[-1]["argv"][2:] == ["-n", "greycat", "delete", "deployment/gateway-wireguard",
                                            "secret/gateway-wireguard", "--ignore-not-found"]


def test_remove_without_group_deletes_the_gateway_objects_only(kube, api):
    api.missing = True
    cke.gateway_remove(remove_env(), **NO_WAIT)
    assert [r["method"] for r in api.requests] == ["GET"]
    assert kube.calls()[-1]["argv"][4] == "delete"


def address(query):
    run = subprocess.run([sys.executable, str(SCRIPT), "gateway-address"], input=json.dumps(query),
                         capture_output=True, text=True, timeout=30, env=os.environ)
    return run


def test_the_address_is_read_from_the_configuration_of_the_peer(kube, api):
    query = {"clever_token": TOKEN, "clever_secret": SECRET, "organisation": ORG, "network_group": NG,
             "peer_name": "test-gateway"}
    run = address(query)
    assert run.returncode == 0 and json.loads(run.stdout) == {"id": "", "ip": ""}
    cke.gateway_config(config_env(), **NO_WAIT)
    run = address(query)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"id": "peer-1", "ip": "10.105.0.1"}


def test_an_unknown_group_stops_the_address(kube, api):
    api.missing = True
    run = address({"clever_token": TOKEN, "clever_secret": SECRET, "organisation": ORG, "network_group": NG,
                   "peer_name": "test-gateway"})
    assert run.returncode == 1 and "HTTP 404" in run.stderr and TOKEN not in run.stderr and SECRET not in run.stderr


def test_the_kubeconfig_file_is_private_and_removed():
    with cke.kubeconfig({"KUBECONFIG_CONTENT": KUBECONFIG}) as path:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert Path(path).read_text() == KUBECONFIG
    assert not os.path.exists(path)
