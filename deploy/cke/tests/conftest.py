"""What the tests of deploy/cke share: a fake kubectl that records its calls, and a fake Clever Cloud API served on
this machine. Nothing reaches a cluster or Clever Cloud.

Every token, key and kubeconfig here is a fake test value, not a secret.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

TOKEN = "test-oauth-token-0123"  # fake test value
SECRET = "test-oauth-secret-4567"  # fake test value
KUBECONFIG = "apiVersion: v1\nkind: Config\n# test-kubeconfig-4567\n"  # fake test value
ORG = "orga_00000000-0000-0000-0000-000000000001"
NG = "ng_00000000-0000-0000-0000-000000000002"
CLUSTER = "kubernetes_01TESTCLUSTER0000000000000000"
# The member of the nodes in the group of the cluster: the cluster ID without its prefix kubernetes_.
MEMBER = "kubernetes-apiserver_01TESTCLUSTER0000000000000000"
DOMAIN = f"{MEMBER}.m.{NG}.cc-ng.cloud"

FAKE_KUBECTL = r'''#!/usr/bin/env python3
import json, os, stat, sys
here = os.environ["FAKE_KUBECTL_DIR"]
args = sys.argv[1:]
config = args[args.index("--kubeconfig") + 1]
mode = stat.S_IMODE(os.stat(config).st_mode)
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": args, "stdin": stdin, "config": open(config).read(), "mode": mode}) + "\n")
rest = args[2:]
def exists(name):
    return os.path.exists(os.path.join(here, name))
if rest[:2] == ["get", "--raw"]:
    sys.exit(1 if exists("not-ready") else 0)
if rest[:2] == ["get", "nodes"]:
    # one node, or the names written in the file nodes; an API that does not answer yet with nodes-fail
    if exists("nodes-fail"):
        print("E1218 memcache.go: couldn't get current server API group list", file=sys.stderr)
        print("error: the server is currently unable to handle the request", file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(open(os.path.join(here, "nodes")).read() if exists("nodes") else "node/test-node\n")
    sys.exit(0)
if rest[2:4] == ["get", "persistentvolumeclaim"]:
    if exists("volume-size"):
        sys.stdout.write(open(os.path.join(here, "volume-size")).read())
    sys.exit(0)
if rest[2:4] == ["rollout", "status"]:
    if exists("never-ready"):
        print("error: timed out waiting for the condition", file=sys.stderr)
        sys.exit(1)
    print("partitioned roll out complete")
    sys.exit(0)
if rest[2:4] == ["get", "statefulset"]:
    print("test-revision-2", end="")
    sys.exit(0)
if rest[2:4] == ["get", "pod"]:
    if exists("pod.json"):
        sys.stdout.write(open(os.path.join(here, "pod.json")).read())
    sys.exit(0)
if rest[2:3] == ["logs"]:
    when = "before it stopped" if "--previous" in rest else "now"
    print(f"[pod/greycat-0/greycat] ERROR: test-last-line-of-the-pod {when}")
    sys.exit(0)
if rest[:3] == ["apply", "-f", "-"]:
    print("applied")
    sys.exit(0)
sys.exit(0)
'''


@pytest.fixture
def kube(tmp_path, monkeypatch):
    """A fake kubectl first in PATH; calls() reads its calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "kubectl"
    state.mkdir()
    (bin_dir / "kubectl").write_text(FAKE_KUBECTL)
    (bin_dir / "kubectl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_KUBECTL_DIR", str(state))

    class Kube:
        dir = state

        @staticmethod
        def calls():
            log = state / "calls.jsonl"
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return Kube()


class FakeApi(BaseHTTPRequestHandler):
    """The Clever Cloud API of one CKE cluster and of its Network Group: the cluster names its group, and the group has
    its range of addresses, its members and its peers."""

    def log_message(self, *args):
        pass

    def answer(self, status, body=None):
        data = (json.dumps(body) if body is not None else "").encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        api = self.server.api
        api.requests.append({"method": method, "path": self.path, "auth": self.headers.get("Authorization")})
        if api.redirect:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        cluster = f"/v4/kubernetes/organisations/{ORG}/clusters/{CLUSTER}"
        group = f"/v4/networkgroups/organisations/{ORG}/networkgroups/{NG}"
        if method == "GET" and self.path == cluster and not api.missing:
            return self.answer(200, {"id": CLUSTER, "networkGroupId": api.group, "topologyConfig": api.topology,
                                     "status": api.status, "creationDate": api.created})
        if not self.path.startswith(group) or api.missing or api.group != NG or api.group_missing:
            return self.answer(404)
        path = self.path[len(group):]
        if method == "GET" and path == "":
            # a peer deleted stays in the group for `linger` more readings
            api.peers = [p for p in api.peers if api.dropped.get(p["id"], 1) > 0]
            api.dropped = {k: v - 1 for k, v in api.dropped.items()}
            return self.answer(200, {"id": NG, "networkIp": api.network, "members": api.members, "peers": api.peers})
        if method == "DELETE" and path.startswith("/external-peers/"):
            api.dropped[path.rsplit("/", 1)[1]] = api.linger
            return self.answer(204)
        if method == "DELETE" and path.startswith("/members/"):
            api.members = [m for m in api.members if m["id"] != path.rsplit("/", 1)[1]]
            return self.answer(204)
        return self.answer(404)

    def do_GET(self):
        self.handle_any("GET")

    def do_DELETE(self):
        self.handle_any("DELETE")


@pytest.fixture
def api(monkeypatch):
    """A cluster whose Network Group shows its member kubernetes-apiserver_<cluster> and the peer of its node."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    server.api = type("State", (), {})()
    server.api.group, server.api.network, server.api.requests = NG, "10.105.0.0/16", []
    server.api.members = [{"id": MEMBER, "kind": "application", "domainName": DOMAIN}]
    server.api.peers = [{"id": "peer-of-the-node", "type": "CleverPeer", "label": "node",
                         "parentMember": MEMBER}]
    server.api.missing, server.api.redirect, server.api.dropped, server.api.linger = False, False, {}, 0
    server.api.group_missing = False  # the group answers 404, as a group just made may
    server.api.topology = {"topology": "ALL_IN_ONE", "replicationFactor": 1, "flavor": "XL"}
    # a cluster made long ago (see NOW in test_cke.py); a new one is not ACTIVE yet, or was created a moment ago
    server.api.status, server.api.created = "ACTIVE", "2026-01-01T00:00:00.000000Z"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("CLEVER_API", f"http://127.0.0.1:{server.server_address[1]}")
    yield server.api
    server.shutdown()
