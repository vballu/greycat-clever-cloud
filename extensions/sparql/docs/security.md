# Triple store: security

This page is for whoever is responsible for the triple store's security, and for clients who issue or narrow tokens: it lists the protections, the GreyCat roles, how Biscuit tokens work and how federated queries stay safe.
Deployment rules (domains, private network, passwords) are in [deployment.md](deployment.md). Every limit's setting is in [settings.md](settings.md).

## Protections at a glance

| Threat | What stops it |
|---|---|
| A query that runs too long or reads too much | Time, call, triple, solution, memory and response limits, in the bridge and in GreyCat |
| A client that takes the whole service | Per-client limits: rate, requests in progress, connections, pending memory |
| Password guessing | Passwords of at least 32 characters; a ceiling on refused credentials per address and per IPv6 /48 |
| A client that fills the disk | A write quota per client that counts what GreyCat really writes ([operations.md](operations.md#the-safety-net-against-disk-exhaustion)) |
| A forged client address | `X-Forwarded-For` trusted only from a listed load balancer |
| Reaching GreyCat directly | GreyCat has no public domain; only the private network reaches it |
| An account with more rights than its job | One GreyCat role per job; the bridge refuses an account that holds more |
| Reading a graph or predicate that is not yours | Biscuit tokens, per graph and per predicate |
| Handing this database's keys to another instance | Federation never forwards the identity it received |
| Two GreyCat instances on one storage | The storage lock ([operations.md](operations.md#the-storage-lock)) |
| `LOAD` reaching the private network | `LOAD` fetches public `http` and `https` addresses only, and refuses an address carrying a user name or password |

## GreyCat roles and their permissions

Roles are declared in `server/project.gcl`. Every exposed function of the project names its permission; none is open to `api`, GreyCat's default.

| Role | Account | Permissions | What it does |
|---|---|---|---|
| `reader` | `reader`, the bridge's `GREYCAT_USER` | `public`, `read` | Reads graphs, counters and the revoked-token list. |
| `writer` | `writer`, the bridge's `GREYCAT_WRITE_USER` | `public`, `read`, `write` | Reads, and writes through the bridge's counted write functions only. |
| `automate` | `automate`, used by the loading tools | `public`, `debug`, `maintenance`, `read`, `write`, `load` | Loads, imports, clears and deletes graphs, follows its tasks, compacts, measures reads. |
| `viewer` | `admin`, by default | `public`, `api`, `debug`, `read` | Reads and opens the Explorer. |
| `full_admin` | `editor`, only when `GC_EDITOR_PASSWORD` is set (`editor = true` in the deployment module); `admin` with `GC_ADMIN_ROLE=full_admin` | `public`, `admin`, `api`, `debug`, `world`, `read`, `write`, `load`, `maintenance`, `revoke`: GreyCat's `admin` role and every permission of the project | Everything: manages accounts and passwords, backs up and exports the store, reads, writes and loads from the Explorer, revokes tokens. |
| `admin` (GreyCat's, with `maintenance` added) | `root` and its token | `public`, `admin`, `api`, `debug`, `world`, `maintenance` | Manages accounts, backs up, compacts. Cannot read graphs or revoke tokens. |

Keep the `writer` password for the bridge alone. The write quota is enforced by the bridge: anyone who holds this password and reaches GreyCat on the private network can write without it.

Keep the `editor` password as you would the `root` one. Through GreyCat's `admin` permission, `editor` can create, change and remove accounts and reset any password (the `writer` one included, which then writes without the bridge quota), back up and export the whole store; its loads count against no quota. Setting `editor` back to `false` stops GreyCat from setting it up at start but does not remove it: remove it with `runtime::Identity::remove`, together with any account it created ("Remove an account turned off" in [operations.md](operations.md#accounts-and-sessions)).

<details>
<summary>Accepted risk: the <code>viewer</code> and <code>full_admin</code> roles keep <code>api</code></summary>

The Explorer needs GreyCat's `api` permission, which also lets the account give itself a session of up to ten years (`runtime::Identity::token`) and a short password until the next start (`runtime::Identity::set_password`). A stolen `admin` session can therefore read every graph, and a stolen `editor` session can also write, load and administer accounts, until the account is removed: follow "After a stolen GreyCat session" in [operations.md](operations.md#accounts-and-sessions). The bridge accounts and `automate` do not have `api`.

</details>

The storage and every backup archive hold the `root` password and the key that signs sessions (`gcdata/security/`): whoever reads them can become `root`. Protect the volume and the object storage, and never copy them to a workstation.

Any logged-in GreyCat account can upload into its own `files/<account>/` folder. GreyCat deletes, every 10 s, anything outside `files/automate/` and `files/root/`, but an upload kept open holds disk space until it closes: watch the machine's free disk, not the size of `files/`.

## Biscuit tokens

A client identifies itself with a password account (`Authorization: Basic …`) or a Biscuit token (`Authorization: Bearer <token>`). A token is signed with the issuer's private key; the bridge holds only the public key, so it checks tokens but cannot issue them. A holder can narrow a token further without any key.
Tokens work on `/sparql`; on `/greycat/…` only with `BRIDGE_TOKENS_GREYCAT_NATIVE=1`, where GreyCat applies the same rights.

| Setting | Issuer | Holder, when narrowing |
|---|---|---|
| Read, or read and write | Yes | Make it read-only |
| Expiry date | Yes | Bring it forward |
| Readable, writable graphs | `--read-graph`, `--write-graph` | Close some (`--close-graph`) |
| Visible predicates | `--predicate` | Hide some (`--hide-predicate`) |
| Limits: duration, calls, triples, response size, memory | `--limit` | Lower them |
| Rate per minute | `--limit requests_per_minute=…` | No |
| Database that accepts it | A rule | `--instance` |
| Query form, kind of update, client address, dates | A rule (`check if form("select")`) | A rule |

The facts a rule can test are listed at the top of `bridge/src/tokens.rs`.

- To forbid every removal, write `reject if update("delete")`, `reject if update("clear")` and `reject if update("drop")`. To protect a graph from every write, use `--close-graph`.
- A token that hides predicates cannot use word search, clear or drop a graph, or read a graph created with an inexact key.
- Rights stop at the graph and the predicate, not the subject or the value.

| Task | Command |
|---|---|
| Generate a key pair | `oxigraph-bridge token keys` |
| Issue | `oxigraph-bridge token issue --user alice --right read --days 30 --read-graph <graph> --hide-predicate <predicate> --limit duration_seconds=20` |
| Narrow | `BRIDGE_BISCUIT_TOKEN="$TOKEN" oxigraph-bridge token attenuate --read-only --days 1 --rule 'check if form("select")'` |
| Restrict to one database | `BRIDGE_BISCUIT_TOKEN="$TOKEN" oxigraph-bridge token attenuate --instance triplestore-b` |
| Read a token and its identifiers | `BRIDGE_BISCUIT_TOKEN="$TOKEN" oxigraph-bridge token inspect` |

The private key comes from `BRIDGE_BISCUIT_PRIVATE_KEY` and never goes on the bridge. On the bridge, set `BRIDGE_BISCUIT_PUBLIC_KEY` and `BRIDGE_INSTANCE_NAME`: each bridge states its name to every token, so a token narrowed with `--instance` works on that database only.

### Revoking a token

Only the `full_admin` role can revoke, and by default nobody has it. Prepare this before you need it, or use the `editor` account if the installation has one:

1. Set `GC_ADMIN_ROLE=full_admin` on GreyCat and restart it.
2. Log in as `admin` (`runtime::Identity::login`).
3. Call `revocation_api::take_back` with the token's identifier (128 hexadecimal digits from `token inspect`). `revocation_api::give_back` reinstates it.

The bridge rereads the list every 30 s; `BRIDGE_BISCUIT_REVOKED_IDS` adds identifiers at start-up. A restore brings back the list as it was at backup time: keep your own record, and revoke again.

## Federated queries

A `SERVICE` block makes the bridge query another instance within the same query. It is off by default.

- The identity that opens this bridge never leaves it. A value for another instance that contains it, as is or in base64, is refused (400).
- The client gives each remote instance its own identity in a `SPARQL-Service-Authorization` line: the address, a space, the full `Authorization` value. The bridge sends it to that address only, and never logs it.
- The bridge calls only the addresses in `BRIDGE_FEDERATION_INSTANCES`, `https` outside the private network, and follows no redirect.
- Only reads are federated. A block inside another block, `SERVICE ?variable`, non-standard functions and relative IRIs are refused.

```text
SPARQL-Service-Authorization: https://sparql.example.org/sparql Bearer <token for that instance>
```

For each remote source, give a token narrowed to that instance (`--instance`), the graphs it needs and a few minutes: a captured copy then opens almost nothing.
All clients of a bridge share its address at the instances it calls, so tune each calling bridge below what the called instances tolerate:

| Setting on the calling bridge | Default | Keep it below, on every called instance |
|---|---|---|
| `BRIDGE_FEDERATION_CALLS_PER_MINUTE` | 10 | `BRIDGE_REFUSED_CREDENTIALS_PER_MINUTE` (30) |
| `BRIDGE_FEDERATION_CALLS_PER_MINUTE_48` | 20 | `BRIDGE_CLIENT_REQUESTS_PER_MINUTE`, if set |
| `BRIDGE_CONCURRENT_REQUESTS` | 8 | `BRIDGE_CLIENT_CONNECTIONS_MAX` (8) |

<details>
<summary>Known limits of federation</summary>

- A remote instance can replay the identity you gave it, against itself.
- A token derived from yours without `--instance`, given for another instance, also opens this bridge.
- Several clients together can still get a calling bridge locked out of an instance.
- On `/sparql`, the number of calls reveals whether a pattern exists locally: use `/greycat/sparql` with an untrusted instance.
- A listed instance must not fetch `GRAPH <iri>` from the network: it could call back into the private network.
- On `/greycat/sparql`, the rewritten query holds about 7,000 remote solutions at the default 512 KiB; blank nodes cannot be joined.

</details>
