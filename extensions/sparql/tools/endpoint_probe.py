"""SPARQL endpoint probe: reports whether each architecture answers, and how fast.

Four checks, in order:
- `bridge`: `GET /`, the bridge is running;
- `greycat`: `GET /health`, GreyCat answers the bridge;
- `embedded_oxigraph`: a canary query on `/sparql`, evaluated by the Oxigraph engine (embedded Oxigraph architecture);
- `greycat_native`: the same query on `/greycat/sparql`, evaluated by the GreyCat engine (GreyCat-native architecture).

Each check is `ok`, `slow` (correct answer, but slower than the threshold) or `down`.
An answer is only correct if its body is: a 200 status is not enough. A maintenance page answers 200, and an empty
store answers 200 with `false` to the canary query. The canary query is therefore a question whose expected answer
is known: an `ASK` that must answer `true` (PROBE_EXPECTED), on both architectures. For a SELECT query, "true" means at
least one row.
The probe prints one JSON line and exits with 0 (all well), 1 (slow) or 2 (down).
It alerts nobody on its own: with PROBE_WEBHOOK, it posts a message there whenever the state is not `ok`.

Settings, from the environment:
- PROBE_URL: the bridge address, without a path. Required;
- PROBE_USER, PROBE_PASSWORD: the bridge account, if it asks for one;
- PROBE_CANARY_QUERY: the canary query, an `ASK` question. Defaults to `ASK { ?s ?p ?o }`, which reads one triple;
- PROBE_EXPECTED: its expected answer, `true` by default (`false` for a question that must answer no);
- PROBE_TIMEOUT_SECONDS: the longest a check may take, 10 by default. Beyond that: down;
- PROBE_SLOW_SECONDS: the slowness threshold, 3 by default;
- PROBE_WEBHOOK: the address the alert message is posted to (JSON `{"text": …}`). Without it, nothing is sent.

Keep the canary query short: the probe goes through the public address, hence through the shared load balancer.
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import common

LEVELS = {"ok": 0, "slow": 1, "down": 2}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """No redirect is followed: urllib replays a redirected POST as a GET, without its body. An alert redirected that
    way would be posted nowhere yet still count as sent; a redirected canary query would no longer be the query. A
    redirect is returned as it is, with its status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# The addresses of the machine itself.
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def direct(url):
    """No proxy towards the machine itself: urllib follows `http_proxy` and `ALL_PROXY` even towards 127.0.0.1, and
    the bridge account would travel in plain text to the proxy. Elsewhere, the machine's proxy is still followed: over
    https, it only sees a tunnel."""
    host = urllib.parse.urlsplit(url).hostname or ""
    return [urllib.request.ProxyHandler({})] if host.lower() in LOOPBACK else []


def fetch(url, data=None, headers=None, timeout=10):
    """One HTTP request: returns (status, body). An HTTP error is an answer, not an exception.
    So is a redirect: it is not followed."""
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.build_opener(NoRedirect, *direct(url)).open(request, timeout=timeout) as response:
            return response.status, response.read(65536)
    except urllib.error.HTTPError as e:
        return e.code, e.read(65536)


def boolean_is(expected):
    """The body check for an answer to an ASK question: SPARQL results in JSON, whose boolean is the expected one.
    Returns the reason for rejecting it, or nothing."""
    def verdict(body):
        try:
            answer = json.loads(body)
        except ValueError:
            return f"the answer is not JSON: {body[:80].decode('utf-8', 'replace')!r}"
        if isinstance(answer, dict) and isinstance(answer.get("boolean"), bool):
            found = answer["boolean"]
        elif isinstance(answer, dict) and isinstance((answer.get("results") or {}).get("bindings"), list):
            # a SELECT canary query: "true" when it returns at least one row
            found = len(answer["results"]["bindings"]) > 0
        else:
            return "the answer is not a SPARQL result"
        return "" if found is expected else f"answer {str(found).lower()}, expected {str(expected).lower()}"
    return verdict


def not_a_page(body):
    """The body check for a liveness answer: not an HTML page (maintenance, a load balancer error)."""
    start = body[:200].lstrip().lower()
    return "the answer is an HTML page, not the bridge's" if start.startswith((b"<!doctype", b"<html")) else ""


def check(name, call, slow, clock=time.monotonic, right=None):
    """Runs one check. `call()` returns (status, body). `right(body)` returns the reason why the body is not the
    expected answer, or nothing. Returns the check, its state, its status and its duration."""
    start = clock()
    try:
        status, body = call()
        reason = "" if status == 200 else f"status {status}"
        if not reason and right is not None:
            reason = right(body or b"")
    except Exception as e:  # noqa: BLE001, any network error means the check is down
        status, reason = 0, f"{type(e).__name__}: {e}"
    seconds = round(clock() - start, 3)
    state = "down" if reason else ("slow" if seconds > slow else "ok")
    return {"check": name, "state": state, "status": status, "seconds": seconds, "reason": reason}


def probe(settings, get=fetch, clock=time.monotonic):
    """The four checks. `settings`: url, user, password, query, timeout, slow."""
    base = settings["url"].rstrip("/")
    headers = {}
    if settings.get("password"):
        pair = f"{settings.get('user', '')}:{settings['password']}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
    asked = {**headers, "Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"}
    query, timeout, slow = settings["query"].encode(), settings["timeout"], settings["slow"]
    right = boolean_is(settings.get("expected", True))
    return [
        check("bridge", lambda: get(f"{base}/", timeout=timeout), slow, clock, not_a_page),
        check("greycat", lambda: get(f"{base}/health", timeout=timeout), slow, clock, not_a_page),
        check("embedded_oxigraph", lambda: get(f"{base}/sparql", data=query, headers=asked, timeout=timeout), slow, clock, right),
        check("greycat_native", lambda: get(f"{base}/greycat/sparql", data=query, headers=asked, timeout=timeout), slow, clock,
              right),
    ]


def verdict(results):
    """The overall state: the worst of the checks."""
    return max((r["state"] for r in results), key=LEVELS.get)


def message(results, url):
    """The alert message: one line per check that is not ok. Empty when all is well."""
    wrong = [r for r in results if r["state"] != "ok"]
    if not wrong:
        return ""
    lines = [f"SPARQL endpoint {url}: {verdict(results)}"]
    for r in wrong:
        detail = r["reason"] or f"{r['seconds']} s"
        lines.append(f"- {r['check']}: {r['state']} ({detail})")
    return "\n".join(lines)


def notify(webhook, text, post=fetch):
    """Posts the message to the alert address. Returns true if it is accepted."""
    body = json.dumps({"text": text}).encode()
    status, _ = post(webhook, data=body, headers={"Content-Type": "application/json"}, timeout=10)
    return 200 <= status < 300


def settings_from(env):
    if not env.get("PROBE_URL"):
        raise SystemExit("PROBE_URL is missing: the bridge address, without a path")
    expected = env.get("PROBE_EXPECTED", "true").strip().lower()
    if expected not in ("true", "false"):
        raise SystemExit(f"PROBE_EXPECTED must be true or false, got {expected!r}")
    return {
        "expected": expected == "true",
        "url": env["PROBE_URL"],
        "user": env.get("PROBE_USER", ""),
        "password": env.get("PROBE_PASSWORD", ""),
        "query": env.get("PROBE_CANARY_QUERY", "ASK { ?s ?p ?o }"),
        # finite numbers, within bounds: with `nan` or `inf`, the probe would never report "slow"
        "timeout": common.number(env, "PROBE_TIMEOUT_SECONDS", 10.0, 0.1, 600),
        "slow": common.number(env, "PROBE_SLOW_SECONDS", 3.0, 0, 600),
    }


def main(env=os.environ, get=fetch, out=print):
    settings = settings_from(env)
    results = probe(settings, get)
    state = verdict(results)
    out(json.dumps({"state": state, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "checks": results},
                   ensure_ascii=False))
    text, webhook = message(results, settings["url"]), env.get("PROBE_WEBHOOK", "")
    if text and webhook:
        try:
            sent, reason = notify(webhook, text, get), "the alert address refused the message"
        except Exception as e:  # noqa: BLE001, an alert that fails to go out must not hide the state
            sent, reason = False, f"{type(e).__name__}: {e}"
        if not sent:
            # an alert nobody receives is reported: otherwise the "down" state would have no witness
            out(json.dumps({"alert": "not sent", "reason": reason}, ensure_ascii=False))
    return LEVELS[state]


if __name__ == "__main__":
    sys.exit(main())
