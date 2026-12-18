#!/usr/bin/env python3
"""Steps of the CKE module run by OpenTofu, on the machine that runs it.

    cke.py apply             applies the manifest MANIFEST (the documents of k8s/, rendered) to the cluster, once its
                             API answers, after checking that the volume greycat-store of NAMESPACE does not shrink
                             below VOLUME_SIZE; then waits ROLLOUT_SECONDS at most (0: no wait) for the GreyCat pod to
                             be ready, and fails with its last log lines otherwise, or as soon as one of its containers
                             stopped with an error and restarts.
    cke.py delete-namespace  deletes the namespace NAMESPACE, and with it every object and the volume of the store, when
                             FORCE_DESTROY is true; nothing otherwise.
    cke.py network-group     prints {"id": ..., "network": ..., "domain": ...}: the Network Group of the cluster, its
                             range of addresses and the domain name of the member of its node, for a cluster that is
                             ALL_IN_ONE with a replication factor of 1 and where kubectl finds one node only (OpenTofu
                             external data source; query: clever_token, clever_secret, organisation, cluster,
                             kubeconfig).
    cke.py gateway-cleanup   removes the WireGuard gateway of an installation that has one (upgrade.tf): the external
                             peer PEER_NAME with the address and the public key of the Secret gateway-wireguard of
                             NAMESPACE, and its parent member, from the Network Group of ORGANISATION that holds it, then
                             the objects gateway-wireguard of NAMESPACE. Without that Secret, no peer is removed.

kubectl reads the kubeconfig KUBECONFIG_CONTENT from a temporary file of mode 0600, removed afterwards. The Clever Cloud
API (CLEVER_API, https://api.clever-cloud.com by default) gets ORGANISATION, and requests signed with CLEVER_TOKEN and
CLEVER_SECRET by oauth_header of deploy/linux/scripts/stack.py. Secrets go through the environment, files of mode
0600 and standard input, never a command line. Every wait is bounded. Errors name what failed, never a secret.
"""

import base64
import contextlib
import datetime
import ipaddress
import json
import os
import re
import subprocess  # nosec B404
import sys
import tempfile
import time
import urllib.error
import urllib.request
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
CLUSTER = re.compile(r"kubernetes_[0-9A-Za-z]+")
PEER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
NAMESPACE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# A domain name of a member of a Network Group, such as kubernetes-apiserver_<cluster>.m.<group>.cc-ng.cloud.
DOMAIN = re.compile(r"[A-Za-z0-9_-]{1,63}(\.[A-Za-z0-9_-]{1,63}){1,8}")
# The member that CKE puts in the Network Group of a cluster: kubernetes-apiserver_ then the cluster ID without its
# prefix kubernetes_. Its peers are the nodes.
APISERVER_MEMBER = "kubernetes-apiserver_"
KUBECTL_SECONDS = 300  # longest time of one kubectl command
API_WAIT_SECONDS = 600  # longest wait for the API, or the Network Group, of a new cluster
# A cluster created this long ago, and ACTIVE, is no longer new: what it does not show then, waiting will not show.
NEW_CLUSTER_SECONDS = 1800
PLATFORM_WAIT_SECONDS = 60  # longest wait for the Network Group to drop a peer or a member removed
GATEWAY = "gateway-wireguard"  # the Deployment and the Secret of a WireGuard gateway
# A WireGuard key: 32 bytes in base64.
WIREGUARD_KEY = re.compile(r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw480]=")
CLAIM = "greycat-store"
STATEFULSET = "greycat"


def setting(env, name, pattern=None):
    value = env.get(name) or ""
    if not value:
        raise CkeError(f"{name} is not set")
    if pattern is not None and not pattern.fullmatch(value):
        raise CkeError(f"{name} has unexpected characters")
    return value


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
    """Deletes NAMESPACE, and the volume with it, only when FORCE_DESTROY is true: force_destroy_data at the last
    apply. Otherwise deletes nothing."""
    namespace = setting(env, "NAMESPACE", NAMESPACE)
    if env.get("FORCE_DESTROY") != "true":
        print(f"the namespace {namespace} kept: force_destroy_data was not true at the last apply")
        return
    with kubeconfig(env) as config:
        wait_api(config, seconds=120, sleep=sleep)
        print(kubectl_ok(config, ["delete", "namespace", namespace, "--ignore-not-found", "--wait=true", "--timeout=600s"],
                         f"the namespace {namespace} cannot be deleted", seconds=660), end="")


# --- Clever Cloud API ------------------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: the signed Authorization header never goes to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Api:
    """Signed requests about one object of the Clever Cloud API: its address is path, under CLEVER_API."""

    def __init__(self, env, path, name):
        self.token = setting(env, "CLEVER_TOKEN")
        self.secret = setting(env, "CLEVER_SECRET")
        self.name = name
        # https only: stack.api_base refuses any other address, but the local one of the tests.
        try:
            base = stack.api_base(env)
        except stack.StackError as error:
            raise CkeError(str(error)) from None
        self.base = f"{base}{path}"

    def request(self, method, path="", missing_ok=False):
        """The body of the answer, or None for a 404 when missing_ok."""
        request = urllib.request.Request(self.base + path, method=method)
        request.add_header("Authorization", stack.oauth_header(self.token, self.secret))
        request.add_header("Accept", "application/json")
        try:
            with OPENER.open(request, timeout=60) as answer:  # nosec B310
                return answer.read().decode()
        except urllib.error.HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise CkeError(f"Clever Cloud refused {method} {path or '/'} on {self.name} (HTTP {error.code})") from None
        except (urllib.error.URLError, TimeoutError) as error:
            raise CkeError(f"Clever Cloud did not answer {method} {path or '/'}: {getattr(error, 'reason', error)}") from None

    def read(self, missing_ok=False):
        text = self.request("GET", missing_ok=missing_ok)
        return None if text is None else json.loads(text)


def group_api(env, group):
    organisation = setting(env, "ORGANISATION", ORGANISATION)
    return Api(env, f"/v4/networkgroups/organisations/{organisation}/networkgroups/{group}", group)


# --- The Network Group of the cluster ---------------------------------------------------------------------------------

# The private ranges of IPv4 (RFC 1918): a Network Group takes its range of addresses in one of them, a /16.
PRIVATE = [ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


def check_network(value):
    """The range of addresses of the group, such as 10.105.0.0/16: a private IPv4 network, /16 or narrower."""
    try:
        network = ipaddress.IPv4Network(value or "")
    except ValueError:
        network = None
    if network is None or network.prefixlen < 16 or not any(network.subnet_of(p) for p in PRIVATE):
        raise CkeError(f"the Network Group gives {value!r} as its range of addresses, not a private IPv4 network of "
                       "/16 or narrower")
    return str(network)


def count_nodes(config):
    """(nodes, cause): the number of nodes that the API of the cluster lists, 0 while it lists none or does not answer
    yet, and the last line kubectl wrote on standard error, such as the cause of a kubeconfig it cannot use."""
    try:
        run = kubectl(config, ["get", "nodes", "-o", "name"], seconds=30)
    except CkeError as error:
        if "not installed" in str(error):
            raise
        return 0, str(error)
    # kubectl writes its errors on standard error: a failed listing counts no node
    errors = [line.strip() for line in run.stderr.splitlines() if line.strip()]
    return len([line for line in run.stdout.splitlines() if line.strip()]), errors[-1] if errors else ""


def cluster_is_new(read, now):
    """Whether the cluster object read from the API is that of a cluster still being made, which may not show its
    group, its member and its node yet: not ACTIVE, or created less than NEW_CLUSTER_SECONDS ago."""
    if read.get("status") != "ACTIVE":
        return True
    try:
        created = datetime.datetime.fromisoformat(read.get("creationDate") or "")
    except (TypeError, ValueError):
        return False
    if created.tzinfo is None:
        return False
    return (now - created).total_seconds() < NEW_CLUSTER_SECONDS


def network_group(query, sleep=time.sleep, seconds=API_WAIT_SECONDS, say=None, now=None):
    """{"id": ..., "network": ..., "domain": ...}: the Network Group that CKE made for the cluster, its range of
    addresses, and the domain name of its member kubernetes-apiserver_<ID> (the cluster kubernetes_<ID>), whose peer is
    the node. Refuses a cluster that may have more than one node, since the Service answers on the node that runs
    GreyCat only: another topology than ALL_IN_ONE with a replication factor of 1 (the other topologies list their
    workers only), or more than one node listed. A new cluster (cluster_is_new) may show none of the group, its member
    and its node yet, and its group may answer 404 for a while: waits for all three, seconds at most. Any other cluster
    fails at once, with the cause that kubectl gives when it lists no node.

    say writes on standard error, which OpenTofu shows only when the data source fails: there, the error of a wait that
    ran out comes after the line that says what it waited for."""
    say = say or (lambda text: print(text, file=sys.stderr))
    now = now or datetime.datetime.now(datetime.timezone.utc)
    env = {"CLEVER_TOKEN": query.get("clever_token"), "CLEVER_SECRET": query.get("clever_secret"),
           "ORGANISATION": query.get("organisation"), "CLUSTER": query.get("cluster"),
           "KUBECONFIG_CONTENT": query.get("kubeconfig"), "CLEVER_API": os.environ.get("CLEVER_API")}
    organisation = setting(env, "ORGANISATION", ORGANISATION)
    cluster = setting(env, "CLUSTER", CLUSTER)
    setting(env, "KUBECONFIG_CONTENT")
    member = APISERVER_MEMBER + cluster.removeprefix("kubernetes_")
    cluster_api = Api(env, f"/v4/kubernetes/organisations/{organisation}/clusters/{cluster}", cluster)
    one_node = ("node_port serves a cluster of one node only, since GreyCat answers on the node it runs on. Set "
                "node_port = null, and reach GreyCat through kubectl port-forward")

    def found():
        read = cluster_api.read()
        topology = read.get("topologyConfig") or {}
        if topology.get("topology") != "ALL_IN_ONE" or topology.get("replicationFactor") != 1:
            raise CkeError(f"the cluster {cluster} is {topology.get('topology')} with a replication factor of "
                           f"{topology.get('replicationFactor')}, not ALL_IN_ONE with 1: {one_node}")
        new[0] = cluster_is_new(read, now)
        group = read.get("networkGroupId")
        if not group:
            return None
        if not NETWORK_GROUP.fullmatch(group):
            raise CkeError(f"the cluster {cluster} names a Network Group with unexpected characters")
        read = group_api(env, group).read(missing_ok=True)
        domain = next((m.get("domainName") for m in (read or {}).get("members") or [] if m.get("id") == member), None)
        if not domain:
            return None
        if not DOMAIN.fullmatch(domain):
            raise CkeError(f"the member {member} has a domain name with unexpected characters")
        return {"id": group, "network": check_network(read.get("networkIp")), "domain": domain}

    new, cause = [False], [""]
    what = f"the cluster {cluster} shows no Network Group with its member {member} and its node"

    def check(config):
        result = found()
        nodes, cause[0] = (0, "") if result is None else count_nodes(config)
        if nodes > 1:
            raise CkeError(f"the cluster {cluster} has {nodes} nodes: {one_node}")
        return result if nodes else None

    def because():
        # the last word of kubectl names why it listed no node, such as a kubeconfig it cannot use
        return f"; kubectl said: {cause[0]}" if cause[0] else ""

    with kubeconfig(env) as config:
        result = check(config)
        if result is not None:
            return result
        if not new[0]:
            raise CkeError(f"{what}, and the cluster is no longer new: nothing is waited for{because()}")
        began = time.monotonic()
        say(f"waiting for the cluster {cluster} to show its Network Group with the member {member}, and its node, "
            f"{seconds} s at most")
        try:
            result = wait_until(lambda: check(config), seconds, what, sleep=sleep, every=10)
        except CkeError as error:
            if str(error).startswith(what):
                raise CkeError(f"{error}{because()}") from None
            raise
    say(f"the Network Group {result['id']} shows {member}, and the cluster its node, after "
        f"{time.monotonic() - began:.0f} s")
    return result


# --- Removal of a WireGuard gateway -----------------------------------------------------------------------------------

def remove_peer(api, peer, sleep=time.sleep):
    """Deletes the external peer, then its parent member, and waits until the group no longer shows them."""
    api.request("DELETE", f"/external-peers/{peer['id']}", missing_ok=True)
    wait_until(lambda: all(p.get("id") != peer["id"] for p in api.read().get("peers") or []),
               PLATFORM_WAIT_SECONDS, f"the peer {peer['id']} is still in {api.name}", sleep=sleep)
    parent = peer.get("parentMember")
    if parent:
        api.request("DELETE", f"/members/{parent}", missing_ok=True)
        wait_until(lambda: all(m.get("id") != parent for m in api.read().get("members") or []),
                   PLATFORM_WAIT_SECONDS, f"the member {parent} is still in {api.name}", sleep=sleep)


# --- WireGuard keys (X25519, RFC 7748), to know the peer of the gateway by its public key ---------------------------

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


def public_key(private):
    return base64.b64encode(x25519(base64.b64decode(private), (9).to_bytes(32, "little"))).decode()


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
    raise CkeError(f"the Secret {GATEWAY} holds a configuration without an IPv4 Address under [Interface]")


def own_gateway(config, namespace):
    """(address, public key) of the gateway of the namespace, read from its Secret gateway-wireguard: the Address of
    [Interface] in wg0.conf, and the public key of private-key. None without the Secret."""
    out = kubectl_ok(config, ["-n", namespace, "get", "secret", GATEWAY, "--ignore-not-found", "-o", "json"],
                     f"the Secret {GATEWAY} of {namespace} cannot be read")
    if not out.strip():
        return None
    data = json.loads(out).get("data") or {}
    try:
        conf = base64.b64decode(data.get("wg0.conf") or "", validate=True).decode()
        private = base64.b64decode(data.get("private-key") or "", validate=True).decode().strip()
    except (ValueError, UnicodeDecodeError):
        raise CkeError(f"the Secret {GATEWAY} of {namespace} holds no readable WireGuard configuration") from None
    if not WIREGUARD_KEY.fullmatch(private):
        raise CkeError(f"the Secret {GATEWAY} of {namespace} holds no WireGuard private key")
    return interface_address(conf), public_key(private)


def gateway_cleanup(env, sleep=time.sleep):
    """Removes the gateway of NAMESPACE, if it has one: the peer PEER_NAME whose address and public key are those of
    the Secret gateway-wireguard of NAMESPACE, from whichever Network Group of ORGANISATION holds it, with its
    parent member; then the objects gateway-wireguard of NAMESPACE. Without that Secret, no peer is removed: another
    installation of the same name, or another peer of the same label, is never touched."""
    namespace = setting(env, "NAMESPACE", NAMESPACE)
    name = setting(env, "PEER_NAME", PEER_NAME)
    organisation = setting(env, "ORGANISATION", ORGANISATION)
    listing = Api(env, f"/v4/networkgroups/organisations/{organisation}/networkgroups",
                  f"the Network Groups of {organisation}")
    with kubeconfig(env) as config:
        gateway = own_gateway(config, namespace)
        if gateway is None:
            print(f"no Secret {GATEWAY} in {namespace}: no gateway, no peer removed")
        else:
            address, key = gateway
            groups = [group.get("id") or "" for group in listing.read()]
            if not all(NETWORK_GROUP.fullmatch(group) for group in groups):
                raise CkeError(f"{organisation} lists a Network Group with unexpected characters")
            # each group read by itself: its peers as they are now
            for group in groups:
                api = group_api(env, group)
                for peer in (api.read(missing_ok=True) or {}).get("peers") or []:
                    if (peer.get("label") == name and peer.get("publicKey") == key
                            and (peer.get("endpoint") or {}).get("ngIp") == address):
                        print(f"removing the gateway peer {name} ({address}) from {group}")
                        remove_peer(api, peer, sleep=sleep)
        kubectl_ok(config, ["-n", namespace, "delete", f"deployment/{GATEWAY}", f"secret/{GATEWAY}",
                            "--ignore-not-found"], "the gateway objects cannot be deleted")


def main(argv):
    try:
        action = argv[1:]
        if action == ["apply"]:
            apply(os.environ)
        elif action == ["delete-namespace"]:
            delete_namespace(os.environ)
        elif action == ["network-group"]:
            json.dump(network_group(json.load(sys.stdin)), sys.stdout)
        elif action == ["gateway-cleanup"]:
            gateway_cleanup(os.environ)
        else:
            raise CkeError("usage: cke.py apply|delete-namespace|network-group|gateway-cleanup")
    except CkeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
