#!/usr/bin/env bash
# Sets or updates the WireGuard configuration of the gateway (k8s/gateway.yaml), then restarts it when it changed.
# OpenTofu runs it at every apply (gateway.tf): a member of the group that restarts changes its address and key, and
# the configuration must list them. It can be run again by hand, from this folder, with the same settings.
# The private key stays in the Secret gateway-wireguard of the cluster, never on a command line, never printed. A
# missing key is generated, and the peer created again with it (its address then changes).
# The Clever Cloud API calls go through scripts/cke.py, signed with the credentials of clever login.
# Settings, as environment variables:
#   GATEWAY_ORGANISATION  required: the Clever Cloud organisation that holds the network (orga_..., or user_...)
#   GATEWAY_NETWORK       required: the Network Group that the gateway joins (ng_...)
#   GATEWAY_PEER          required: the name of the external peer of the gateway in that network
#   GATEWAY_NAMESPACE     the Kubernetes namespace of GreyCat and of the gateway (greycat by default)
#   GATEWAY_MTU           1280 by default
#   GATEWAY_PORT          listen port, 50500 by default
#   KUBECONFIG_CONTENT    required: the kubeconfig of the cluster, written for kubectl to a file of mode 0600
#   CLEVER_TOKEN, CLEVER_SECRET  required: the OAuth token and secret of clever login
#   LATE_MEMBERS          members (app_..., separated by commas) that must have joined the network before the
#                         configuration is read, LATE_MEMBERS_WAIT_SECONDS at most (600 by default)
set -euo pipefail
HELPER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cke.py"
# The organisation that holds the network: a setting, never written in the repository.
ORG="${GATEWAY_ORGANISATION:-}"
case "$ORG" in
  orga_*|user_*) ;;
  *) echo "GATEWAY_ORGANISATION must give the ID of the Clever Cloud organisation (orga_..., or user_...)." >&2; exit 2 ;;
esac
# The network and the peer: settings of the installation, never written in the repository. A name or an ID, without a
# space or a character that would change the command.
named() {
  if [ -z "$2" ]; then
    echo "$1 is required: it has no default, it belongs to each installation." >&2; exit 2
  fi
  case "$2" in
    -*|*[!A-Za-z0-9_.-]*) echo "$1 must be a name of letters, digits, '.', '_' and '-', without a leading '-': stopping" >&2; exit 2 ;;
  esac
}
NG="${GATEWAY_NETWORK:-}"
PEER="${GATEWAY_PEER:-}"
named GATEWAY_NETWORK "$NG"
named GATEWAY_PEER "$PEER"
SPACE="${GATEWAY_NAMESPACE:-greycat}"
case "$SPACE" in
  ""|-*|*[!a-z0-9-]*) echo "GATEWAY_NAMESPACE must be a Kubernetes namespace name (lower-case letters, digits, '-'): stopping" >&2; exit 2 ;;
esac
# MTU: the WireGuard packets cross the network of the pods, which has its own encapsulation already. Without this
# limit, large packets are fragmented or lost and the throughput collapses.
MTU="${GATEWAY_MTU:-1280}"
case "$MTU" in
  ""|0*|*[!0-9]*) echo "GATEWAY_MTU must be a whole number, got '$MTU': stopping" >&2; exit 2 ;;
esac
if [ "${#MTU}" -gt 5 ] || [ "$MTU" -lt 576 ] || [ "$MTU" -gt 9000 ]; then
  echo "GATEWAY_MTU must be from 576 to 9000, got $MTU: stopping" >&2; exit 2
fi
# Listen port: the platform caps the outgoing UDP of each virtual machine at 1,000 packets per second, except from
# source ports 50000 to 50999 towards destination ports 45000 to 59999, the exception of the mesh of the Network
# Groups. An external peer that listens from 50000 to 50999 is in both ranges: neither direction is capped. Outside
# this range the tunnel is held to the cap.
PORT="${GATEWAY_PORT:-50500}"
case "$PORT" in *[!0-9]*|""|0*) echo "GATEWAY_PORT must be a port number, got '$PORT': stopping" >&2; exit 1;; esac
if [ "${#PORT}" -gt 5 ] || [ "$PORT" -gt 65535 ]; then echo "GATEWAY_PORT must be a port number, got '$PORT': stopping" >&2; exit 1; fi
if [ "$PORT" -lt 50000 ] || [ "$PORT" -gt 50999 ]; then
  echo "warning: port $PORT is outside 50000 to 50999, the platform will cap the tunnel at 1,000 packets per second" >&2
fi
# The kubeconfig is checked before any call: without it, the configuration could not be set.
if [ -z "${KUBECONFIG_CONTENT:-}" ]; then
  echo "KUBECONFIG_CONTENT is empty: the kubeconfig of the cluster. Stopping before any call." >&2
  exit 2
fi
umask 077
work="$(mktemp -d "${TMPDIR:-/tmp}/gateway.XXXXXXXX")"
trap '/bin/rm -rf "$work"' EXIT
conf="$work/wg0.conf"
printf '%s' "$KUBECONFIG_CONTENT" > "$work/kubeconfig"
kube() { kubectl --kubeconfig "$work/kubeconfig" "$@"; }
# The settings of scripts/cke.py.
export ORGANISATION="$ORG" NETWORK_GROUP="$NG" PEER_NAME="$PEER"

# A member that joins the network after this run would be missing from the configuration: wait for it first.
if [ -n "${LATE_MEMBERS:-}" ]; then
  python3 "$HELPER" gateway-wait
fi
# The private key is set by the shell itself: as an argument of a command, any process of the machine could read it
# (ps). It goes to cke.py on its standard input, and to the Secret from a file of mode 0600.
key="$(kube -n "$SPACE" get secret gateway-wireguard --ignore-not-found -o 'jsonpath={.data.private-key}')"
key="$(printf '%s' "$key" | base64 -d 2>/dev/null)" || key=""
if [ -z "$key" ] || ! public="$(printf '%s' "$key" | python3 "$HELPER" public-key 2>/dev/null)"; then
  key="$(python3 "$HELPER" new-key)"
  public="$(printf '%s' "$key" | python3 "$HELPER" public-key)"
fi
# The peer with this public key (created, or created again when its key differs), and its configuration. A failure of
# cke.py stops the script here.
config="$(PUBLIC_KEY="$public" python3 "$HELPER" gateway-config)"
config="${config//<%PrivateKey%>/$key}"
printf '%s' "$key" > "$work/private-key"
unset key
# MTU and ListenPort under [Interface], in place of those the platform may give. awk, not sed: the sed of macOS does not
# read \n as a new line in all its releases.
printf '%s\n' "$config" | awk -v mtu="$MTU" -v port="$PORT" '
  /^\[/ { section = $0 }
  section == "[Interface]" && /^(ListenPort|MTU)[[:space:]]*=/ { next }
  { print }
  $0 == "[Interface]" { print "MTU = " mtu; print "ListenPort = " port }' > "$conf"
unset config
grep -q '^PrivateKey *= *[^<[:space:]]' "$conf" || { echo "configuration without a private key, stopping" >&2; exit 1; }
kube -n "$SPACE" create secret generic gateway-wireguard --from-file=wg0.conf="$conf" \
  --from-file=private-key="$work/private-key" --dry-run=client -o yaml | kube apply -f - > /dev/null
# Restarting the gateway makes it take the configuration: if it fails, the gateway still runs with the old one. That
# failure stops the script: it never says "configuration set" without the configuration being taken. The annotation is
# a digest of the configuration: an unchanged configuration restarts nothing.
if command -v sha256sum > /dev/null; then digest="$(sha256sum < "$conf")"; else digest="$(shasum -a 256 < "$conf")"; fi
if ! kube -n "$SPACE" patch deployment gateway-wireguard --type merge \
  -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"gateway/configuration\":\"${digest:0:16}\"}}}}}" > /dev/null; then
  echo "configuration set in the Secret, but the gateway could not be restarted: kubectl -n $SPACE rollout restart deployment gateway-wireguard" >&2
  exit 1
fi
# No peer is not an error: a group that the module has just created has no member yet. The members that join later
# reach the configuration at the next run (each apply, or late_members).
echo "configuration set: $(grep -c '^\[Peer\]' "$conf" || true) peer(s)"
