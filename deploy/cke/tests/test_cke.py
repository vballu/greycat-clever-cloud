"""Tests of scripts/cke.py: kubectl steps against a fake kubectl, Clever Cloud steps against a fake Clever Cloud API
served on this machine (conftest.py). Nothing reaches a cluster or Clever Cloud.

Every token, key and kubeconfig here is a fake test value, not a secret.
"""

import base64
import datetime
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
from conftest import (CLUSTER, DOMAIN, GATEWAY_PRIVATE_KEY, GATEWAY_PUBLIC_KEY, KUBECONFIG, MEMBER, NG, ORG, OTHER_NG, SECRET,
                      TOKEN, gateway_peer, gateway_secret)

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
    cke.delete_namespace({"KUBECONFIG_CONTENT": KUBECONFIG, "NAMESPACE": "greycat", "FORCE_DESTROY": "true"}, **NO_WAIT)
    assert kube.calls()[-1]["argv"][2:] == ["delete", "namespace", "greycat", "--ignore-not-found", "--wait=true",
                                            "--timeout=600s"]


@pytest.mark.parametrize("force", ["false", "", None, "True"])
def test_without_force_destroy_data_the_namespace_is_kept(kube, capsys, force):
    env = {"KUBECONFIG_CONTENT": KUBECONFIG, "NAMESPACE": "greycat", "FORCE_DESTROY": force}
    cke.delete_namespace({k: v for k, v in env.items() if v is not None}, **NO_WAIT)
    assert kube.calls() == []
    assert "the namespace greycat kept: force_destroy_data was not true" in capsys.readouterr().out


def test_a_wrong_namespace_is_refused_before_kubectl(kube):
    for value in ("Greycat", "-n", "a b", ""):
        with pytest.raises(cke.CkeError, match="NAMESPACE"):
            cke.delete_namespace({"KUBECONFIG_CONTENT": KUBECONFIG, "NAMESPACE": value, "FORCE_DESTROY": "true"},
                                 **NO_WAIT)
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


# --- network-group ----------------------------------------------------------------------------------------------------

QUERY = {"clever_token": TOKEN, "clever_secret": SECRET, "organisation": ORG, "cluster": CLUSTER, "kubeconfig": KUBECONFIG}
# The time of the tests: the fake cluster was created long before, unless a test makes it new (NEW).
NOW = datetime.datetime(2026, 12, 18, 12, 0, tzinfo=datetime.timezone.utc)
NEW = "2026-12-18T11:50:00.000000Z"
# One reading, no wait: a test that expects a group already there fails at once when it does not find it.
ONCE = {"sleep": lambda seconds: None, "seconds": 0, "say": lambda text: None, "now": NOW}


def test_the_group_of_the_cluster_its_range_and_the_domain_of_its_node_are_read(kube, api):
    assert cke.network_group(QUERY, **ONCE) == {"id": NG, "network": "10.105.0.0/16", "domain": DOMAIN}
    assert [r["path"] for r in api.requests] == [f"/v4/kubernetes/organisations/{ORG}/clusters/{CLUSTER}",
                                                 f"/v4/networkgroups/organisations/{ORG}/networkgroups/{NG}"]
    signature = urllib.parse.quote(f"{cke.stack.CLEVER_TOOLS_CONSUMER[1]}&{SECRET}", safe="")
    assert all(r["method"] == "GET" and r["auth"].startswith("OAuth ") and f'oauth_token="{TOKEN}"' in r["auth"]
               and f'oauth_signature="{signature}"' in r["auth"] for r in api.requests)
    calls = kube.calls()
    assert [c["argv"][2:] for c in calls][-1] == ["get", "nodes", "-o", "name"]
    assert all(c["config"] == KUBECONFIG and c["mode"] == 0o600 for c in calls)
    no_secret_on_command_lines(calls, "test-kubeconfig-4567", TOKEN, SECRET)


def test_a_cluster_of_more_than_one_node_is_refused(kube, api):
    (kube.dir / "nodes").write_text("node/a\nnode/b\n")
    with pytest.raises(cke.CkeError, match="has 2 nodes: node_port serves a cluster of one node only"):
        cke.network_group(QUERY, **ONCE)


@pytest.mark.parametrize("topology", [
    {"topology": "DEDICATED_COMPUTE", "replicationFactor": 1}, {"topology": "DISTRIBUTED", "replicationFactor": 1},
    {"topology": "ALL_IN_ONE", "replicationFactor": 3}, {"topology": "ALL_IN_ONE"}, None,
])
def test_a_cluster_of_another_topology_is_refused_before_its_group_is_asked(kube, api, topology):
    """The other topologies list their workers only in kubectl get nodes: the count of nodes would miss the others."""
    api.topology = topology
    with pytest.raises(cke.CkeError, match="not ALL_IN_ONE with 1: node_port serves a cluster of one node only"):
        cke.network_group(QUERY, **ONCE)
    assert [r["path"] for r in api.requests] == [f"/v4/kubernetes/organisations/{ORG}/clusters/{CLUSTER}"]
    assert kube.calls() == []


def waiting(api, kube, changes):
    """A sleep that applies changes[n] after the n-th sleep, and refuses to sleep past the last change."""
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        assert len(sleeps) <= len(changes), "still waiting once everything shows"
        changes[len(sleeps) - 1]()
    return sleep, sleeps


def test_a_new_cluster_is_waited_for_until_its_group_shows_the_member_of_its_node(kube, api):
    members, api.members, api.group, api.group_missing, api.created = api.members, [], None, True, NEW
    steps = [lambda: None, lambda: setattr(api, "group", NG),  # named by the cluster, still 404
             lambda: None, lambda: setattr(api, "group_missing", False),  # the group answers, without the member
             lambda: None, lambda: setattr(api, "members", members)]
    sleep, sleeps = waiting(api, kube, steps)
    said = []
    assert cke.network_group(QUERY, sleep=sleep, seconds=60, say=said.append, now=NOW)["domain"] == DOMAIN
    assert sleeps == [10] * 6
    assert said[0] == (f"waiting for the cluster {CLUSTER} to show its Network Group with the member {MEMBER}, and its "
                       "node, 60 s at most")
    assert said[1].startswith(f"the Network Group {NG} shows {MEMBER}, and the cluster its node, after ")
    assert len(said) == 2


@pytest.mark.parametrize("status, created", [("ACTIVE", NEW), ("DEPLOYING", "2026-01-01T00:00:00.000000Z"),
                                             ("DEPLOYING", None)])
def test_a_new_cluster_is_waited_for_until_its_api_lists_its_node(kube, api, status, created):
    """New: created less than 30 minutes ago, or not ACTIVE yet."""
    api.status, api.created = status, created
    (kube.dir / "nodes-fail").touch()
    steps = [lambda: None, lambda: ((kube.dir / "nodes-fail").unlink(), (kube.dir / "nodes").write_text("")),
             lambda: None, lambda: (kube.dir / "nodes").write_text("node/test-node\n")]
    sleep, sleeps = waiting(api, kube, steps)
    assert cke.network_group(QUERY, sleep=sleep, seconds=60, say=lambda text: None, now=NOW)["domain"] == DOMAIN
    assert sleeps == [10] * 4


@pytest.mark.parametrize("created", ["2026-12-18T11:29:59.000000Z", "not a date", "2026-12-18T11:50:00", None, 1797000000,
                                     ["2026-12-18T11:50:00Z"]])
def test_a_cluster_that_is_no_longer_new_fails_at_once_with_the_cause_of_kubectl(kube, api, created):
    """ACTIVE and created 30 minutes ago or more, or at a time that cannot be read: no wait, and the last line that
    kubectl wrote, about a server it cannot reach, names the cause."""
    api.created = created
    (kube.dir / "nodes-fail").touch()
    with pytest.raises(cke.CkeError, match=f"shows no Network Group with its member {MEMBER} and its node, and the "
                                           "cluster is no longer new: nothing is waited for; kubectl said: error: the "
                                           "server is currently unable to handle the request$"):
        cke.network_group(QUERY, sleep=lambda seconds: pytest.fail("an old cluster is not waited for"), seconds=600,
                          say=lambda text: pytest.fail("nothing is waited for"), now=NOW)


def test_a_kubeconfig_that_kubectl_cannot_use_is_named_when_the_wait_ends(kube, api):
    """The fake kubectl, with nodes-fail, writes the error of a server it cannot reach as its last line."""
    api.created = NEW
    (kube.dir / "nodes-fail").touch()
    with pytest.raises(cke.CkeError, match="and its node after 0 s; kubectl said: error: the server is currently "
                                           "unable to handle the request$"):
        cke.network_group(QUERY, **ONCE)


def test_a_new_cluster_whose_node_never_shows_stops_at_the_bound(kube, api):
    api.created = NEW
    (kube.dir / "nodes").write_text("")
    with pytest.raises(cke.CkeError, match=f"shows no Network Group with its member {MEMBER} and its node after 0 s$"):
        cke.network_group(QUERY, **ONCE)


def test_a_group_already_there_is_read_without_a_word(kube, api):
    said = []
    cke.network_group(QUERY, sleep=lambda seconds: None, seconds=0, say=said.append, now=NOW)
    assert said == []


def test_a_new_cluster_whose_group_never_shows_stops_at_the_bound(kube, api):
    api.group, api.created = None, NEW
    with pytest.raises(cke.CkeError, match=f"the cluster {CLUSTER} shows no Network Group with its member {MEMBER} "
                                           "and its node after 0 s$"):
        cke.network_group(QUERY, **ONCE)


def test_an_old_cluster_without_its_group_fails_at_once(kube, api):
    api.group = None
    with pytest.raises(cke.CkeError, match="and the cluster is no longer new: nothing is waited for$"):
        cke.network_group(QUERY, **ONCE)


@pytest.mark.parametrize("group", ["ng_1;x", "ng_../../x", "kubernetes_01"])
def test_a_malformed_group_id_is_refused_before_the_group_is_asked(kube, api, group):
    api.group = group
    with pytest.raises(cke.CkeError, match="names a Network Group with unexpected characters"):
        cke.network_group(QUERY, **ONCE)
    assert [r["path"] for r in api.requests] == [f"/v4/kubernetes/organisations/{ORG}/clusters/{CLUSTER}"]


@pytest.mark.parametrize("other", ["kubernetes-apiserver_01OTHER", f"kubernetes-apiserver_{CLUSTER}"])
def test_the_member_of_another_cluster_is_not_taken(kube, api, other):
    api.members = [{"id": other, "domainName": DOMAIN.replace(MEMBER, other)}]
    with pytest.raises(cke.CkeError, match="shows no Network Group with its member"):
        cke.network_group(QUERY, **ONCE)


@pytest.mark.parametrize("network", ["192.0.2.0/24.1", "203.0.113.0/24", "10.0.0.0/4", "10.105.0.1/16", "10.104.0.0/15",
                                     "10.0.0.0/8", "", None])
def test_a_range_that_is_not_a_private_network_of_a_16_or_narrower_is_refused(kube, api, network):
    api.network = network
    with pytest.raises(cke.CkeError, match="not a private IPv4 network of /16 or narrower"):
        cke.network_group(QUERY, **ONCE)


@pytest.mark.parametrize("network", ["10.105.0.0/16", "172.16.4.0/24", "192.168.0.0/16"])
def test_a_private_range_of_a_16_or_narrower_is_taken(kube, api, network):
    api.network = network
    assert cke.network_group(QUERY, **ONCE)["network"] == network


@pytest.mark.parametrize("domain", [f"{DOMAIN} x", f"{DOMAIN}:1/", "localhost", f"{DOMAIN}#"])
def test_a_domain_name_with_unexpected_characters_is_refused(kube, api, domain):
    api.members[0]["domainName"] = domain
    with pytest.raises(cke.CkeError, match="domain name with unexpected characters"):
        cke.network_group(QUERY, **ONCE)


@pytest.mark.parametrize("changes, name", [
    ({"cluster": "kubernetes_01/../x"}, "CLUSTER"), ({"cluster": None}, "CLUSTER"),
    ({"organisation": "app_1"}, "ORGANISATION"), ({"clever_token": None}, "CLEVER_TOKEN"),
    ({"clever_secret": None}, "CLEVER_SECRET"), ({"kubeconfig": None}, "KUBECONFIG_CONTENT"),
])
def test_wrong_queries_stop_before_any_call(kube, api, changes, name):
    with pytest.raises(cke.CkeError, match=name):
        cke.network_group({**QUERY, **changes}, **ONCE)
    assert api.requests == [] and kube.calls() == []


def test_a_redirect_is_refused_and_the_signature_stays_with_the_api(kube, api):
    api.redirect = True
    with pytest.raises(cke.CkeError, match="HTTP 302"):
        cke.network_group(QUERY, **ONCE)
    assert [r["path"] for r in api.requests if r["path"] == "/elsewhere"] == []


@pytest.mark.parametrize("address", ["http://api.clever-cloud.com", "https://api.example.test/path", "ftp://x",
                                     "http://127.0.0.1.example.test", "https://user@api.example.test"])
def test_an_api_address_that_is_not_https_is_refused_before_any_call(kube, api, monkeypatch, address):
    monkeypatch.setenv("CLEVER_API", address)
    with pytest.raises(cke.CkeError, match="CLEVER_API"):
        cke.network_group(QUERY, **ONCE)
    assert api.requests == []


def data_source(query):
    return subprocess.run([sys.executable, str(SCRIPT), "network-group"], input=json.dumps(query),
                          capture_output=True, text=True, timeout=30, env=os.environ)


def test_the_data_source_prints_the_group_as_json(kube, api):
    run = data_source(QUERY)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"id": NG, "network": "10.105.0.0/16", "domain": DOMAIN}


def test_an_unknown_cluster_stops_the_data_source_without_a_secret_in_its_message(kube, api):
    api.missing = True
    run = data_source(QUERY)
    assert run.returncode == 1 and "HTTP 404" in run.stderr
    assert all(secret not in run.stderr for secret in (TOKEN, SECRET, "test-kubeconfig-4567"))


# --- gateway-cleanup (upgrade.tf) -------------------------------------------------------------------------------------

def remove_env(**changes):
    env = {"CLEVER_TOKEN": TOKEN, "CLEVER_SECRET": SECRET, "ORGANISATION": ORG, "PEER_NAME": "test-gateway",
           "NAMESPACE": "greycat", "KUBECONFIG_CONTENT": KUBECONFIG,
           "CLEVER_API": os.environ.get("CLEVER_API", "http://127.0.0.1:9"), **changes}
    return {k: v for k, v in env.items() if v is not None}


def test_x25519_matches_rfc_7748():
    alice = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
    bob = bytes.fromhex("5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb")
    base = (9).to_bytes(32, "little")
    assert cke.x25519(alice, base).hex() == "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
    shared = "4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742"
    assert cke.x25519(alice, cke.x25519(bob, base)).hex() == shared
    assert cke.x25519(bob, cke.x25519(alice, base)).hex() == shared
    assert cke.public_key(GATEWAY_PRIVATE_KEY) == GATEWAY_PUBLIC_KEY


def own_gateway(api, kube):
    """The gateway of this installation: its Secret, and its peer and parent member in the group of the cluster."""
    gateway_secret(kube)
    gateway_peer(api.peers)
    api.members.append({"id": "external_test-parent-1", "kind": "EXTERNAL"})


def test_the_cleanup_removes_the_peer_of_the_secret_its_member_and_the_gateway_objects_and_nothing_else(kube, api):
    nodes = ([dict(m) for m in api.members], [dict(p) for p in api.peers])
    own_gateway(api, kube)
    # in the same group: an application's peer of that name, and two peers of that label with another address or key
    api.peers.append({"id": "peer-of-an-application", "type": "CleverPeer", "label": "test-gateway",
                      "parentMember": "app_00000000-0000-0000-0000-000000000012"})
    gateway_peer(api.peers, address="10.105.0.9", number=2)
    gateway_peer(api.peers, key=cke.public_key("YLdoC3pnG45cSx2Sd9KLdVG+1CwWKC3AQ0BG4SnJIBI="), number=3)
    # in another group: the gateway of another installation of the same name, at the same address
    gateway_peer(api.other_peers, number=4, key=cke.public_key("aLdoC3pnG45cSx2Sd9KLdVG+1CwWKC3AQ0BG4SnJIBI="))
    other = [dict(p) for p in api.other_peers]
    cke.gateway_cleanup(remove_env(), **NO_WAIT)
    assert api.members == nodes[0]
    assert [p["id"] for p in api.peers] == [p["id"] for p in nodes[1]] + [
        "peer-of-an-application", "peer-of-the-gateway-2", "peer-of-the-gateway-3"]
    assert api.other_peers == other
    deletes = [r["path"].split(NG, 1)[1] for r in api.requests if r["method"] == "DELETE"]
    assert deletes == ["/external-peers/peer-of-the-gateway-1", "/members/external_test-parent-1"]
    # the list of the groups, then each group by itself
    groups = f"/v4/networkgroups/organisations/{ORG}/networkgroups"
    assert api.requests[0]["path"] == groups
    assert {f"{groups}/{NG}", f"{groups}/{OTHER_NG}"} <= {r["path"] for r in api.requests if r["method"] == "GET"}
    assert [c["argv"][2:] for c in kube.calls()] == [
        ["-n", "greycat", "get", "secret", "gateway-wireguard", "--ignore-not-found", "-o", "json"],
        ["-n", "greycat", "delete", "deployment/gateway-wireguard", "secret/gateway-wireguard", "--ignore-not-found"]]
    no_secret_on_command_lines(kube.calls(), "test-kubeconfig-4567", TOKEN, SECRET, GATEWAY_PRIVATE_KEY)


def test_without_the_secret_of_a_gateway_no_peer_is_removed(kube, api, capsys):
    """A fresh installation, or one whose gateway left no Secret: the peers of that label stay, wherever they are."""
    gateway_peer(api.peers)
    gateway_peer(api.other_peers, number=2)
    cke.gateway_cleanup(remove_env(), **NO_WAIT)
    assert [p["id"] for p in api.peers][-1] == "peer-of-the-gateway-1" and len(api.other_peers) == 1
    assert api.requests == []
    assert "no Secret gateway-wireguard in greycat: no gateway, no peer removed" in capsys.readouterr().out
    assert kube.calls()[-1]["argv"][2:5] == ["-n", "greycat", "delete"]


@pytest.mark.parametrize("data, cause", [
    ({"wg0.conf": "!!", "private-key": "!!"}, "no readable WireGuard configuration"),
    ({"wg0.conf": base64.b64encode(b"[Interface]\nAddress = 10.105.0.5/16\n").decode(),
      "private-key": base64.b64encode(b"not-a-key").decode()}, "no WireGuard private key"),
    ({"wg0.conf": base64.b64encode(b"[Peer]\nAddress = 10.105.0.5/16\n").decode(),
      "private-key": base64.b64encode(GATEWAY_PRIVATE_KEY.encode()).decode()}, "without an IPv4 Address"),
])
def test_an_unreadable_secret_stops_the_cleanup_before_any_change(kube, api, data, cause):
    (kube.dir / "gateway-secret.json").write_text(json.dumps({"kind": "Secret", "data": data}))
    gateway_peer(api.peers)
    with pytest.raises(cke.CkeError, match=cause) as failure:
        cke.gateway_cleanup(remove_env(), **NO_WAIT)
    assert GATEWAY_PRIVATE_KEY not in str(failure.value)
    assert [r for r in api.requests if r["method"] == "DELETE"] == [] and len(kube.calls()) == 1


def test_the_cleanup_waits_until_the_group_drops_the_peer_before_its_member(kube, api):
    own_gateway(api, kube)
    api.linger = 2
    sleeps = []
    cke.gateway_cleanup(remove_env(), sleep=sleeps.append)
    assert len(sleeps) == 2 and "peer-of-the-gateway-1" not in [p["id"] for p in api.peers]
    # on the group: read, peer deleted, read until it is gone (twice more), member deleted, read
    assert [r["method"] for r in api.requests if NG in r["path"]] == ["GET", "DELETE", "GET", "GET", "GET", "DELETE",
                                                                      "GET"]


def test_a_peer_that_never_leaves_the_group_stops_the_cleanup_at_the_bound(kube, api, monkeypatch):
    own_gateway(api, kube)
    api.linger = 10 ** 6
    monkeypatch.setattr(cke, "PLATFORM_WAIT_SECONDS", 0)
    with pytest.raises(cke.CkeError, match=f"the peer peer-of-the-gateway-1 is still in {NG} after 0 s"):
        cke.gateway_cleanup(remove_env(), **NO_WAIT)
    assert [c["argv"][4] for c in kube.calls()] == ["get"]


def test_a_listed_group_id_with_unexpected_characters_stops_the_cleanup_before_any_change(kube, api):
    own_gateway(api, kube)
    api.other_id = "ng_../../x"
    with pytest.raises(cke.CkeError, match="lists a Network Group with unexpected characters"):
        cke.gateway_cleanup(remove_env(), **NO_WAIT)
    assert [r["method"] for r in api.requests] == ["GET"] and [c["argv"][4] for c in kube.calls()] == ["get"]


@pytest.mark.parametrize("changes, name", [
    ({"PEER_NAME": "a b"}, "PEER_NAME"), ({"PEER_NAME": None}, "PEER_NAME"), ({"NAMESPACE": "a_b"}, "NAMESPACE"),
    ({"ORGANISATION": "app_1"}, "ORGANISATION"), ({"CLEVER_TOKEN": None}, "CLEVER_TOKEN"),
])
def test_wrong_cleanup_settings_stop_before_any_call(kube, api, changes, name):
    with pytest.raises(cke.CkeError, match=name):
        cke.gateway_cleanup(remove_env(**changes), **NO_WAIT)
    assert api.requests == [] and kube.calls() == []


def test_the_kubeconfig_file_is_private_and_removed():
    with cke.kubeconfig({"KUBECONFIG_CONTENT": KUBECONFIG}) as path:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert Path(path).read_text() == KUBECONFIG
    assert not os.path.exists(path)
