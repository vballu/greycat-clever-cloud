# GreyCat

This page is for anyone who reads or writes the GCL programs of this repository: it explains what GreyCat is, how a program is laid out, how to use the Explorer, and what the launcher does around GreyCat.

## What GreyCat is

GreyCat is a database and an application server in one binary, `greycat`. You write a program in its language, GCL. The binary compiles it, serves its functions over HTTP, manages users and stores the data in a persistent graph. There is no SQL and no separate web server.

| Classic stack | GreyCat |
|---|---|
| A table schema | Types in the program (`type Sensor { … }`) |
| SQL queries | Functions of the program, called over HTTP |
| A database server plus an application | One process that is both |
| Indexes created by the database | Indexes kept by the program (`nodeIndex`) |

The programs of this repository use these versions, set in each `project.gcl`:

| Library | Version |
|---|---|
| `std` (GreyCat itself) | `8.4.666-stable` |
| `explorer` | `8.4.133-stable` |

The full reference ships with GreyCat: once it is installed, read `lib/std/skills/` in the program folder (`SKILL.md`, then one file per topic in `reference/`).

## How a program is laid out

```
extensions/sparql/server/
├── project.gcl      entry point: libraries, permissions, roles, included folders
├── src/             the GCL code and its *_test.gcl files
├── lib/             installed libraries (std, explorer)
├── bin/             the greycat binary
├── gcdata/          the stored data
└── files/           files uploaded by users
```

`project.gcl`, abridged:

```gcl
@library("std", "8.4.666-stable");
@library("explorer", "8.4.133-stable");
@permission("read", "read the graphs");
@role("reader", "public", "read");
@include("src");
```

- `@library` loads a library at a given version. `std` is required.
- `@permission` declares a permission, `@role` a role and its permissions.
- `@include` loads a whole folder. There is no `import`: all included code is visible everywhere.

### The language in brief

GCL looks like TypeScript. The differences you meet first:

| In GCL | Means |
|---|---|
| `Stats { sensors: 1 }` | Creates an object. There is no `new`. |
| `String?`, `x ?? "default"` | Only a type with `?` can be null. |
| `n->readings` | The object behind a node. |
| `@expose`, `@permission("read")` | Callable over HTTP, with this permission. |
| `@test` in a `*_test.gcl` file | A test, run by `greycat test`. |

### Nodes: what is stored

An ordinary value lives for one call. A node is stored: it survives restarts and is loaded only when read. Module variables (`var x: …` outside a function) are the roots of the stored graph and must be nodes.

| Node type | Holds |
|---|---|
| `node<T>` | One object |
| `nodeIndex<K, V>` | A persistent dictionary, sorted by key |
| `nodeTime<T>` | One value per instant, read by range |
| `nodeList<T>` | A list indexed by an integer |
| `nodeGeo<T>` | Values indexed by position |

Two rules for storage. GreyCat never changes a block in place: every write makes a new copy, and the old one stays until compaction. So keep each node small (a few kilobytes), and key a stored index by a number (a hash), never by a text a client chooses.

### Tasks and transactions

- Every HTTP call is a task, run on a worker. Every task is a transaction: its writes are kept only if the function ends without error.
- Two tasks that change the same key at the same time conflict, and the second fails ("incompatible fusion"). The client sends it again.
- A call is cut after `--request_ttl` (20 s by default). For a long job, send the header `task: true`: GreyCat answers at once with a task number, and you follow the task.
- An error in `main` does not stop `greycat serve`: the server starts without what followed the error. The launcher can check that `main` registered everything (`PROGRAM_START_CHECK`).

### Calling a function

`POST /<module>::<function>`, with a JSON array of the arguments. Log in first with `POST /runtime::Identity::login` and `["name", "password"]`, then send the token in the `Authorization` header:

```bash
curl -s -X POST "$APP/load_api::stats" -H "Authorization: $TOKEN" -d '["<graph name>"]'
```

### Commands

| Command | Does |
|---|---|
| `greycat build` | Compiles without running. |
| `greycat serve` | Starts the server (port 8080). |
| `greycat test` | Runs the `@test` functions. |
| `greycat run [function]` | Runs a function once (`main` by default). |
| `greycat backup`, `restore`, `defrag` | Backup, restore and offline compaction, server stopped. |

## What the launcher does around GreyCat

You do not start `greycat` by hand on a deployment. The launcher in `deploy/launcher/` installs GreyCat at a checked version, compiles the program and runs its GCL tests (`build.sh`), then takes a lock on the storage, sets the accounts and starts the server (`run.sh`). Its settings and contract are in [deploy/launcher/README.md](../deploy/launcher/README.md).

## The Explorer

The Explorer is GreyCat's web interface, served under `/explorer/`. It shows the data, the tasks and the memory of a running server.
GreyCat never has a public address: reach the Explorer over the private network (`http://<GreyCat private address>:8080/explorer/`) and log in with the `admin` account, whose password is `GC_ADMIN_PASSWORD`.

![Explorer dashboard](images/explorer-dashboard.jpg)

| Page | Shows | Permission |
|---|---|---|
| Dashboard | Workers, memory, host; scheduled tasks for an account that can read them | `debug` |
| Graph | Module variables, nodes and their values; functions to call | |
| Tasks | Running tasks and history, with logs | `admin` for other accounts' tasks |
| Performance | Memory, evictions and duration of each function over time, with findings | `debug` |
| Scheduler | Scheduled tasks, to pause or resume | `admin` |
| Files | Files uploaded by each account | |
| Users | Accounts and roles | `admin` |
| Logs | The server log and grouped errors | `admin` |
| Abi | Types and functions of the program | |

![Explorer Tasks page](images/explorer-tasks.jpg)

Tasks show who created them. `root` is GreyCat's own scheduler (tidying, word indexing, file sweeping), `automate` is the tools, and `admin` is a person using the Explorer. An account sees only its own tasks unless its role lets it read others': this capture uses the `admin` account's default role, so it shows only its own tasks.

By default the `admin` account has a read-only role (`GC_ADMIN_ROLE=viewer` on the triple store). To see the Scheduler, Users and Logs pages and other accounts' tasks, set `GC_ADMIN_ROLE=full_admin` and restart GreyCat. Set it back once you are done.

<details>
<summary>Turning on the Performance page</summary>

The page stays empty until both are in place:

- `main` calls `explorer::Monitor::start()` at every start (the triple store and `examples/metrics` do);
- `GREYCAT_METRICS=host,task,http` is set in `greycat_settings` of the deployment.

Figures are kept for a year. The findings depend on the server: the one in this capture is an example.

![Explorer Performance page](images/explorer-performance.jpg)

![Explorer Scheduler page](images/explorer-scheduler.jpg)

</details>

Do not run a heavy function in a loop from the Explorer: `runtime::Runtime::store_stats` can keep a worker busy for minutes on a large database.
