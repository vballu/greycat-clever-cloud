#!/usr/bin/env python3
"""Steps of the CKE module run by OpenTofu, on the machine that runs it.

    cke.py apply             applies the manifest MANIFEST (the documents of k8s/, rendered) to the cluster, once its
                             API answers, after checking that the volume greycat-store of NAMESPACE does not shrink
                             below VOLUME_SIZE; then waits ROLLOUT_SECONDS at most (0: no wait) for the GreyCat pod to
                             be ready, and fails with its last log lines otherwise, or as soon as one of its containers
                             stopped with an error and restarts.
    cke.py delete-namespace  deletes the namespace NAMESPACE, and with it every object and the volume of the store.
    cke.py gateway-remove    removes the peer PEER_NAME and its parent member from NETWORK_GROUP, then the gateway
                             objects of NAMESPACE.
    cke.py gateway-address   prints {"id": ..., "ip": ...}, the ID and the address of the peer in the group, or empty
                             strings without one (OpenTofu external data source; query: clever_token,
                             clever_secret, organisation, network_group, peer_name).

The steps of scripts/gateway_wireguard.sh, which sets the configuration of the gateway:
    cke.py gateway-wait      waits, LATE_MEMBERS_WAIT_SECONDS at most (600 by default), until each member of
                             LATE_MEMBERS (IDs separated by commas) has a peer with a public key in NETWORK_GROUP: a
                             configuration read before would leave them out.
    cke.py gateway-config    makes sure that the external peer PEER_NAME of NETWORK_GROUP exists with the public key
                             PUBLIC_KEY (created, or created again when its key differs), then prints its WireGuard
                             configuration, with the slot of its private key.
    cke.py new-key           prints a new WireGuard private key.
    cke.py public-key        prints the public key of the private key read on standard input.

kubectl reads the kubeconfig KUBECONFIG_CONTENT from a temporary file of mode 0600, removed afterwards. The Clever Cloud
API (CLEVER_API, https://api.clever-cloud.com by default) gets ORGANISATION, and requests signed with CLEVER_TOKEN and
CLEVER_SECRET by oauth_header of deploy/linux/scripts/stack.py. Secrets go through the environment, files of mode
0600 and standard input, never a command line. Every wait is bounded. Errors name what failed, never a secret.
"""

import base64
import contextlib
import json
import os
import re
import subprocess  # nosec B404
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location

# The scripts of deploy/linux, beside this module: the OAuth signature of Clever Cloud requests comes from there.
_spec = spec_from_file_location("stack", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "linux",
                                                       "scripts", "stack.py"))
stack = module_from_spec(_spec)
_spec.loader.exec_module(stack)


class CkeError(Exception):
    pass


ORGANISATION = re.compile(r"(orga|user)_[0-9a-f-]+")
NETWORK_GROUP = re.compile(r"ng_[0-9a-f-]+")
PEER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
NAMESPACE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
KUBECTL_SECONDS = 300  # longest time of one kubectl command
API_WAIT_SECONDS = 600  # longest wait for the API of a new cluster
PLATFORM_WAIT_SECONDS = 60  # longest wait for the Network Group to show a member or a peer created or removed
# Longest wait for each late member to have a peer in the group: an application joins it with its instance, which
# starts after the deployment of the application (a build included), not when OpenTofu creates the application.
LATE_MEMBERS_WAIT_SECONDS = 600
MEMBER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
# A WireGuard key: 32 bytes in base64.
WIREGUARD_KEY = re.compile(r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw480]=")
SECRET = "gateway-wireguard"
DEPLOYMENT = "gateway-wireguard"
CLAIM = "greycat-store"
STATEFULSET = "greycat"
NG_DOMAIN = "cc-ng.cloud"


def setting(env, name, pattern=None):
    value = env.get(name) or ""
    if not value:
        raise CkeError(f"{name} is not set")
    if pattern is not None and not pattern.fullmatch(value):
        raise CkeError(f"{name} has unexpected characters")
    return value


def whole(env, name, lowest, highest, why=""):
    value = env.get(name) or ""
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value) or not lowest <= int(value) <= highest:
        raise CkeError(f"{name} is a whole number from {lowest} to {highest}{why}, got {value!r}")
    return int(value)


# --- Waits ------------------------------------------------------------------------------------------------------------

def wait_until(check, seconds, what, sleep=time.sleep, every=2):
    """Calls check until it returns a true value, which it returns, for seconds at most."""
    end = time.monotonic() + seconds
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() >= end:
            raise CkeError(f"{what} after {seconds} s")
        sleep(every)


# --- kubectl ----------------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def kubeconfig(env):
    """The path of a temporary file of mode 0600 that holds KUBECONFIG_CONTENT, removed on exit."""
    content = setting(env, "KUBECONFIG_CONTENT")
    handle, path = tempfile.mkstemp(prefix="cke-kubeconfig.")
    try:
        with os.fdopen(handle, "w") as file:
            file.write(content)
        yield path
    finally:
        os.unlink(path)


def kubectl(config, args, stdin=None, seconds=KUBECTL_SECONDS):
    """One kubectl command, bounded in time, its standard input stdin or nothing. Returns the completed process."""
    feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(["kubectl", "--kubeconfig", config, *args],  # nosec B603 B607
                              capture_output=True, text=True, timeout=seconds, **feed)
    except FileNotFoundError:
        raise CkeError("kubectl is not installed on this machine") from None
    except subprocess.TimeoutExpired:
        raise CkeError(f"kubectl {args[0]} did not finish in {seconds} s") from None


def kubectl_ok(config, args, what, stdin=None, seconds=KUBECTL_SECONDS):
    run = kubectl(config, args, stdin=stdin, seconds=seconds)
    if run.returncode != 0:
        raise CkeError(f"{what}: {run.stderr.strip()[-500:]}")
    return run.stdout


def wait_api(config, seconds=API_WAIT_SECONDS, sleep=time.sleep):
    """A new cluster answers some time after the provider has created it."""
    def ready():
        try:
            return kubectl(config, ["get", "--raw", "/readyz", "--request-timeout=10s"], seconds=30).returncode == 0
        except CkeError as error:
            if "not installed" in str(error):
                raise
            return False

    wait_until(ready, seconds, "the API of the cluster does not answer", sleep=sleep, every=10)


# A Kubernetes quantity: a decimal number, then a binary suffix (Ki to Ei), a decimal one (n, u, m, k, M to E), or a
# decimal exponent (e3, E-2), or nothing.
QUANTITY = re.compile(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))"
                      r"(Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|M|G|T|P|E|[eE][+-]?[0-9]+)?")
SUFFIXES = {"Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40, "Pi": 2 ** 50, "Ei": 2 ** 60,
            "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"), "k": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9,
            "T": 10 ** 12, "P": 10 ** 15, "E": 10 ** 18}


def quantity_bytes(quantity):
    """The value of a Kubernetes quantity, such as 20Gi, 1.5Gi, 20G or 21474836480, or None when it cannot be read."""
    found = QUANTITY.fullmatch(quantity.strip())
    if not found:
        return None
    number, suffix = Decimal(found[1]), found[2] or ""
    if re.fullmatch(r"[eE][+-]?[0-9]+", suffix):
        return number * Decimal(10) ** int(suffix[1:])
    return number * SUFFIXES.get(suffix, 1)


def check_volume(config, namespace, wanted):
    """A volume never shrinks: kubectl apply would refuse it halfway through the manifest, after the other objects. A
    size that cannot be read is left to kubectl apply."""
    current = kubectl_ok(config, ["-n", namespace, "get", "persistentvolumeclaim", CLAIM, "--ignore-not-found", "-o",
                                  "jsonpath={.spec.resources.requests.storage}"],
                         f"the volume {CLAIM} cannot be read").strip()
    wanted_bytes, current_bytes = quantity_bytes(wanted), quantity_bytes(current) if current else None
    if wanted_bytes is not None and current_bytes is not None and wanted_bytes < current_bytes:
        raise CkeError(f"volume_size {wanted} is smaller than the volume {CLAIM}, {current}: a volume never "
                       "shrinks. Nothing is applied")


ROLLOUT_STEP_SECONDS = 30  # how often the wait for GreyCat looks for a container that stopped with an error


def crashed(config, namespace, name):
    """The container of the pod of the current revision of the StatefulSet that stopped with an error and restarts, or
    None. A pod of the earlier revision, on its way out, is not judged."""
    revision = kubectl(config, ["-n", namespace, "get", "statefulset", name, "-o", "jsonpath={.status.updateRevision}"],
                       seconds=60).stdout.strip()
    run = kubectl(config, ["-n", namespace, "get", "pod", f"{name}-0", "--ignore-not-found", "-o", "json"], seconds=60)
    if run.returncode != 0 or not run.stdout.strip():
        return None
    pod = json.loads(run.stdout)
    if not revision or ((pod.get("metadata") or {}).get("labels") or {}).get("controller-revision-hash") != revision:
        return None
    status = pod.get("status") or {}
    for container in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or []):
        waiting = (container.get("state") or {}).get("waiting") or {}
        stopped = (container.get("lastState") or {}).get("terminated") or {}
        if waiting.get("reason") == "CrashLoopBackOff" or (
                container.get("restartCount", 0) > 0 and stopped.get("exitCode", 0) != 0):
            return container.get("name")
    return None


def wait_rollout(config, namespace, seconds, sleep=time.sleep, clock=time.monotonic):
    """Waits until the pod of the StatefulSet is ready, at most seconds. Fails with its last log lines past it, or as
    soon as one of its containers has stopped with an error and restarted: the build or the launcher stopped it, and
    it would only stop again."""
    if seconds == 0:
        return
    name = STATEFULSET
    end = clock() + seconds
    while True:
        step = max(1, min(ROLLOUT_STEP_SECONDS, int(end - clock())))
        run = kubectl(config, ["-n", namespace, "rollout", "status", f"statefulset/{name}", f"--timeout={step}s"],
                      seconds=step + 60)
        if run.returncode == 0:
            print(run.stdout, end="")
            return
        container = crashed(config, namespace, name)
        if container is not None:
            logs = kubectl(config, ["-n", namespace, "logs", f"pod/{name}-0", "-c", container, "--previous",
                                    "--tail=40"], seconds=60)
            raise CkeError(f"the container {container} of {name}-0 stopped with an error and restarts: GreyCat will "
                           f"not start this way. Last lines before it stopped:\n{(logs.stdout or logs.stderr).strip()}")
        if clock() >= end:
            logs = kubectl(config, ["-n", namespace, "logs", f"pod/{name}-0", "--all-containers", "--prefix",
                                    "--tail=40"], seconds=60)
            raise CkeError(f"GreyCat is not ready after {seconds} s (greycat_start_seconds): "
                           f"{run.stderr.strip()[-300:]}\nLast lines of the pod:\n{(logs.stdout or logs.stderr).strip()}")
        # rollout status may also have failed at once (the API, a pod not yet created): no busy loop.
        sleep(5)


def apply(env, sleep=time.sleep, clock=time.monotonic):
    manifest = setting(env, "MANIFEST")
    namespace = setting(env, "NAMESPACE", NAMESPACE)
    volume = setting(env, "VOLUME_SIZE")
    rollout = env.get("ROLLOUT_SECONDS") or "0"
    if not re.fullmatch(r"[0-9]{1,6}", rollout):
        raise CkeError("ROLLOUT_SECONDS is a whole number of seconds")
    with kubeconfig(env) as config:
        wait_api(config, sleep=sleep)
        check_volume(config, namespace, volume)
        print(kubectl_ok(config, ["apply", "-f", "-"], "kubectl apply failed", stdin=manifest), end="")
        wait_rollout(config, namespace, int(rollout), sleep=sleep, clock=clock)


def delete_namespace(env, sleep=time.sleep):
    namespace = setting(env, "NAMESPACE", NAMESPACE)
    with kubeconfig(env) as config:
        wait_api(config, seconds=120, sleep=sleep)
        print(kubectl_ok(config, ["delete", "namespace", namespace, "--ignore-not-found", "--wait=true", "--timeout=600s"],
                         f"the namespace {namespace} cannot be deleted", seconds=660), end="")


# --- WireGuard keys (X25519, RFC 7748) --------------------------------------------------------------------------------

P = 2 ** 255 - 19


def x25519(scalar, point):
    """The X25519 function of RFC 7748, on 32-byte strings."""
    k = bytearray(scalar)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    n = int.from_bytes(k, "little")
    x1 = int.from_bytes(point, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        bit = (n >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = (x2 + z2) % P, (x2 - z2) % P
        aa, bb = a * a % P, b * b % P
        e = (aa - bb) % P
        c, d = (x3 + z3) % P, (x3 - z3) % P
        da, cb = d * a % P, c * b % P
        x3, z3 = (da + cb) ** 2 % P, x1 * (da - cb) ** 2 % P
        x2, z2 = aa * bb % P, e * (aa + 121665 * e) % P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, P - 2, P) % P).to_bytes(32, "little")


def new_private_key():
    key = bytearray(os.urandom(32))
    key[0] &= 248
    key[31] &= 127
    key[31] |= 64
    return base64.b64encode(bytes(key)).decode()


def public_key(private):
    return base64.b64encode(x25519(base64.b64decode(private), (9).to_bytes(32, "little"))).decode()


# --- Network Group API ------------------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: the signed Authorization header never goes to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Api:
    def __init__(self, env):
        self.token = setting(env, "CLEVER_TOKEN")
        self.secret = setting(env, "CLEVER_SECRET")
        organisation = setting(env, "ORGANISATION", ORGANISATION)
        self.group = setting(env, "NETWORK_GROUP", NETWORK_GROUP)
        # https only: stack.api_base refuses any other address, but the local one of the tests.
        try:
            base = stack.api_base(env)
        except stack.StackError as error:
            raise CkeError(str(error)) from None
        self.base = f"{base}/v4/networkgroups/organisations/{organisation}/networkgroups/{self.group}"

    def request(self, method, path="", body=None, missing_ok=False):
        """The body of the answer, or None for a 404 when missing_ok."""
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Authorization", stack.oauth_header(self.token, self.secret))
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with OPENER.open(request, timeout=60) as answer:  # nosec B310
                return answer.read().decode()
        except urllib.error.HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise CkeError(f"Clever Cloud refused {method} {path or '/'} on {self.group} (HTTP {error.code})") from None
        except (urllib.error.URLError, TimeoutError) as error:
            raise CkeError(f"Clever Cloud did not answer {method} {path or '/'}: {getattr(error, 'reason', error)}") from None

    def read(self, missing_ok=False):
        text = self.request("GET", missing_ok=missing_ok)
        return None if text is None else json.loads(text)

    def peers(self, name):
        group = self.read()
        return [p for p in group.get("peers") or [] if p.get("label") == name]

    def one_peer(self, name):
        found = self.peers(name)
        if len(found) > 1:
            raise CkeError(f"{len(found)} peers of {self.group} are named {name}: a peer name is unique in its group, "
                           "remove the others or choose gateway.peer_name")
        return found[0] if found else None

    def create_peer(self, name, key, sleep=time.sleep):
        """The external peer, with a parent member of its own, as clever ng create external makes it."""
        member = f"external_{uuid.uuid4()}"
        self.request("POST", "/members", {"id": member, "label": f"Parent of {name}", "kind": "EXTERNAL",
                                          "domainName": f"{member}.m.{self.group}.{NG_DOMAIN}"})
        wait_until(lambda: any(m.get("id") == member for m in self.read().get("members") or []),
                   PLATFORM_WAIT_SECONDS, f"the parent member of {name} does not show in {self.group}", sleep=sleep)
        try:
            self.request("POST", "/external-peers", {"peerRole": "CLIENT", "publicKey": key, "label": name,
                                                     "parentMember": member})
        except CkeError:
            # A parent member without its peer would stay in the group for ever: it goes with the failure.
            self.request("DELETE", f"/members/{member}", missing_ok=True)
            raise
        return wait_until(lambda: self.one_peer(name), PLATFORM_WAIT_SECONDS,
                          f"the peer {name} does not show in {self.group}", sleep=sleep)

    def remove_peer(self, peer, sleep=time.sleep):
        self.request("DELETE", f"/external-peers/{peer['id']}", missing_ok=True)
        wait_until(lambda: all(p.get("id") != peer["id"] for p in self.read().get("peers") or []),
                   PLATFORM_WAIT_SECONDS, f"the peer {peer['id']} is still in {self.group}", sleep=sleep)
        parent = peer.get("parentMember")
        if parent:
            self.request("DELETE", f"/members/{parent}", missing_ok=True)
            wait_until(lambda: all(m.get("id") != parent for m in self.read().get("members") or []),
                       PLATFORM_WAIT_SECONDS, f"the member {parent} is still in {self.group}", sleep=sleep)

    def configuration(self, peer):
        text = self.request("GET", f"/peers/{peer['id']}/wireguard/configuration")
        if text.startswith('"'):
            text = json.loads(text)
        return text


def interface_address(config):
    """The address of the peer in its group: Address of [Interface]."""
    section = ""
    for line in config.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Interface]" and re.match(r"Address\s*=", line):
            address = line.split("=", 1)[1].strip().split(",")[0].split("/")[0].strip()
            if re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}", address):
                return address
    raise CkeError("the configuration of the peer has no IPv4 Address under [Interface]")


def late_members(env):
    """The members to wait for (LATE_MEMBERS), and how long (LATE_MEMBERS_WAIT_SECONDS)."""
    members = [m.strip() for m in (env.get("LATE_MEMBERS") or "").split(",") if m.strip()]
    for member in members:
        if not MEMBER_ID.fullmatch(member):
            raise CkeError(f"LATE_MEMBERS holds {member!r}, which is not the ID of a member, such as app_...")
    seconds = whole(env, "LATE_MEMBERS_WAIT_SECONDS", 1, 86400) if env.get("LATE_MEMBERS_WAIT_SECONDS") else \
        LATE_MEMBERS_WAIT_SECONDS
    return members, seconds


def wait_members(api, members, seconds, sleep=time.sleep, clock=time.monotonic, say=print, every=10):
    """Returns once each member has a peer with a public key in the group (an application: one per running instance),
    which the WireGuard configuration of the gateway then lists. Says what it waits for once, then each member that
    joins. Past `seconds`, stops the apply."""
    began, waiting = clock(), list(members)
    say(f"waiting for {', '.join(waiting)} to have a peer in {api.group}, {seconds} s at most, before the sync")
    while True:
        peers = api.read().get("peers") or []
        joined = [m for m in waiting if any(p.get("parentMember") == m and p.get("publicKey") for p in peers)]
        for member in joined:
            say(f"{member} has a peer in {api.group} after {clock() - began:.0f} s")
        waiting = [m for m in waiting if m not in joined]
        if not waiting:
            return
        left = seconds - (clock() - began)
        if left <= 0:
            raise CkeError(f"{', '.join(waiting)} still has no peer in {api.group} after {seconds} s: its instance has "
                           "not joined the group (still deploying, or stopped). The gateway would not know it: once it "
                           "runs, run tofu apply again")
        sleep(min(every, left))


def gateway_wait(env, sleep=time.sleep, clock=time.monotonic):
    members, seconds = late_members(env)
    api = Api(env)
    if members:
        wait_members(api, members, seconds, sleep, clock)


def gateway_config(env, sleep=time.sleep):
    """The WireGuard configuration of the peer PEER_NAME with the key PUBLIC_KEY, created (again) when needed."""
    name = setting(env, "PEER_NAME", PEER_NAME)
    key = setting(env, "PUBLIC_KEY", WIREGUARD_KEY)
    api = Api(env)
    peer = api.one_peer(name)
    if peer is not None and peer.get("publicKey") != key:
        print(f"the peer {name} has another key than the one of the Secret {SECRET}: created again, with a new address",
              file=sys.stderr)
        api.remove_peer(peer, sleep=sleep)
        peer = None
    if peer is None:
        peer = api.create_peer(name, key, sleep=sleep)
    return api.configuration(peer)


def read_public_key(text):
    """The public key of the private key text, or an error when it is not a WireGuard key."""
    private = text.strip()
    if not WIREGUARD_KEY.fullmatch(private):
        raise CkeError("the private key is not a WireGuard key")
    return public_key(private)


def gateway_remove(env, sleep=time.sleep):
    namespace = setting(env, "NAMESPACE", NAMESPACE)
    name = setting(env, "PEER_NAME", PEER_NAME)
    api = Api(env)
    if api.read(missing_ok=True) is not None:
        for peer in api.peers(name):
            api.remove_peer(peer, sleep=sleep)
    with kubeconfig(env) as config:
        kubectl_ok(config, ["-n", namespace, "delete", f"deployment/{DEPLOYMENT}", f"secret/{SECRET}",
                            "--ignore-not-found"], "the gateway objects cannot be deleted")


def gateway_address(query):
    env = {"CLEVER_TOKEN": query.get("clever_token"), "CLEVER_SECRET": query.get("clever_secret"),
           "ORGANISATION": query.get("organisation"),
           "NETWORK_GROUP": query.get("network_group"), "CLEVER_API": os.environ.get("CLEVER_API")}
    name = setting({"PEER_NAME": query.get("peer_name")}, "PEER_NAME", PEER_NAME)
    api = Api(env)
    peer = api.one_peer(name)
    if peer is None:
        return {"id": "", "ip": ""}
    return {"id": peer["id"], "ip": interface_address(api.configuration(peer))}


def main(argv):
    try:
        action = argv[1:]
        if action == ["apply"]:
            apply(os.environ)
        elif action == ["delete-namespace"]:
            delete_namespace(os.environ)
        elif action == ["gateway-wait"]:
            gateway_wait(os.environ)
        elif action == ["gateway-config"]:
            print(gateway_config(os.environ))
        elif action == ["new-key"]:
            print(new_private_key())
        elif action == ["public-key"]:
            print(read_public_key(sys.stdin.read()))
        elif action == ["gateway-remove"]:
            gateway_remove(os.environ)
        elif action == ["gateway-address"]:
            json.dump(gateway_address(json.load(sys.stdin)), sys.stdout)
        else:
            raise CkeError("usage: cke.py apply|delete-namespace|gateway-remove|gateway-address|gateway-wait|gateway-config|"
                           "new-key|public-key")
    except CkeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
