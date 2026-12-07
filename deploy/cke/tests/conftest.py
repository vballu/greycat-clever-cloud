"""What the tests of deploy/cke share: a fake kubectl that records its calls, and a fake Network Group API served on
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

FAKE_KUBECTL = r'''#!/usr/bin/env python3
import base64, json, os, stat, subprocess, sys
here = os.environ["FAKE_KUBECTL_DIR"]
args = sys.argv[1:]
config = args[args.index("--kubeconfig") + 1]
mode = stat.S_IMODE(os.stat(config).st_mode)
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": args, "stdin": stdin, "config": open(config).read(), "mode": mode}) + "\n")
# what every process of the machine shows on its command line during the call
with open(os.path.join(here, "ps.txt"), "a") as log:
    log.write(subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout)
rest = args[2:]
def exists(name):
    return os.path.exists(os.path.join(here, name))
if rest[:2] == ["get", "--raw"]:
    sys.exit(1 if exists("not-ready") else 0)
if rest[2:4] == ["get", "secret"]:
    if exists("secret-key"):
        sys.stdout.write(open(os.path.join(here, "secret-key")).read())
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
if rest[2:5] == ["create", "secret", "generic"] and "--dry-run=client" in rest:
    data = {}
    for item in rest:
        if item.startswith("--from-file="):
            key, path = item[len("--from-file="):].split("=", 1)
            data[key] = base64.b64encode(open(path, "rb").read()).decode()
    print(json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": rest[5], "namespace": rest[1]},
                      "data": data}))
    sys.exit(0)
if rest[:3] == ["apply", "-f", "-"]:
    # the Secret of the gateway comes as JSON (kubectl create --dry-run above); a manifest of k8s/ as YAML
    document = json.loads(stdin) if stdin.startswith("{") else {}
    if document.get("kind") == "Secret":
        open(os.path.join(here, "secret-key"), "w").write(document["data"]["private-key"])
        open(os.path.join(here, "wg0.conf"), "w").write(base64.b64decode(document["data"]["wg0.conf"]).decode())
    print("applied")
    sys.exit(0)
if "patch" in rest and exists("patch-fails"):
    print("patch refused", file=sys.stderr)
    sys.exit(1)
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


class FakeGroup(BaseHTTPRequestHandler):
    """The Network Group API of one group: members, external peers and their WireGuard configuration."""

    def log_message(self, *args):
        pass

    def answer(self, status, body=None, text=None):
        data = (text if text is not None else json.dumps(body) if body is not None else "").encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        api = self.server.api
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        api.requests.append({"method": method, "path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        prefix = f"/v4/networkgroups/organisations/{ORG}/networkgroups/{NG}"
        if api.redirect and self.path.startswith(prefix):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self.path.startswith(prefix) or api.missing:
            return self.answer(404)
        path = self.path[len(prefix):]
        if method == "GET" and path == "":
            return self.answer(200, {"id": NG, "members": api.members, "peers": api.peers})
        if method == "POST" and path == "/members":
            api.members.append({"id": body["id"], "label": body["label"], "kind": body["kind"]})
            return self.answer(204)
        if method == "POST" and path == "/external-peers":
            if api.peer_fails:
                return self.answer(500)
            api.count += 1
            peer = {"id": f"peer-{api.count}", "label": body["label"], "publicKey": body["publicKey"],
                    "parentMember": body["parentMember"], "type": "ExternalPeer"}
            api.peers.append(peer)
            return self.answer(201, {"id": peer["id"]})
        if method == "DELETE" and path.startswith("/external-peers/"):
            api.peers = [p for p in api.peers if p["id"] != path.rsplit("/", 1)[1]]
            return self.answer(204)
        if method == "DELETE" and path.startswith("/members/"):
            api.members = [m for m in api.members if m["id"] != path.rsplit("/", 1)[1]]
            return self.answer(204)
        if method == "GET" and path.endswith("/wireguard/configuration"):
            number = path.split("/")[2].split("-")[1]
            return self.answer(200, text=api.config.replace("ADDRESS", f"10.105.0.{number}"))
        return self.answer(404)

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_DELETE(self):
        self.handle_any("DELETE")


CONFIG = ("[Interface]\nPrivateKey = <%PrivateKey%>\nAddress = ADDRESS/16\nListenPort = 12345\n\n"
          "[Peer]\nPublicKey = test-public-key-of-a-member\nAllowedIPs = 10.105.0.9/32\nEndpoint = 192.0.2.1:50001\n")


@pytest.fixture
def api(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGroup)
    server.api = type("State", (), {})()
    server.api.members, server.api.peers, server.api.requests = [], [], []
    server.api.count, server.api.missing, server.api.config = 0, False, CONFIG
    server.api.redirect, server.api.peer_fails = False, False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("CLEVER_API", f"http://127.0.0.1:{server.server_address[1]}")
    yield server.api
    server.shutdown()
