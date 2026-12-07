# The GreyCat launcher

This page is for anyone who writes a GCL program for deploy/linux or deploy/cke: it says what the launcher does and what a program declares to it.

The launcher is the set of shell scripts both deployments use to build and start a GCL program. It installs GreyCat from checked archives and runs the GCL tests. At start-up it lets one GreyCat at a time write to a store, sets up the accounts, and stops on any unknown, missing or malformed setting.

```bash
deploy/launcher/assemble.sh examples/hello server   # copy the program and add scripts/
cd server
./scripts/build.sh                                  # install GreyCat, compile, run the GCL tests
GC_STORE_DIR=/mnt/store ./scripts/run.sh            # take the lock, set up the accounts, start
```

## Program settings

The deployment passes what is specific to the program as `PROGRAM_*` settings. A wrong value stops the build or the start, naming it.

| Setting | Meaning | Default |
|---|---|---|
| `PROGRAM_ACCOUNTS` | `account:role:password setting`, one per account. | none |
| `PROGRAM_ADMIN_ROLE` | The role of `admin`. | required |
| `PROGRAM_START_CHECK` | A function that returns `registrations: complete` once `main` has registered everything. | none |
| `PROGRAM_PREFIXES`, `PROGRAM_SETTING_NAMES` | The program's setting prefixes, and the names declared under them. | `GC_` only |
| `PROGRAM_CEILINGS`, `PROGRAM_RANGES` | Whole-number settings, and `NAME:lowest:highest` ranges. | none |
| `PROGRAM_BUILD_HOOK` | A script run before the GCL tests. | none |
| `PROGRAM_CHECKSUMS_FILE` | Checksums of other GreyCat versions. | `scripts/greycat_checksums.txt` |
| `PROGRAM_FILES_ON_STORE` | `1` keeps GreyCat's `files/` with the data. | `0` |
| `PROGRAM_WARM_UP_FUNCTION`, `_ARGUMENTS`, `_ACCOUNT`, `_PASSWORD`, `_FILE` | A function called with each line of the file when `GC_WARM_UP=1`. | none |

<details>
<summary>GreyCat settings the launcher accepts</summary>

`run.sh` passes on these `GREYCAT_` settings and stops on any other: `GREYCAT_REQUEST_TTL`, `GREYCAT_WORKERS`, `GREYCAT_WORKERS_SMALL`, `GREYCAT_WORKERS_LARGE`, `GREYCAT_CACHE_RATIO_SMALL`, `GREYCAT_CACHE_RATIO_LARGE`, `GREYCAT_METRICS`, `GREYCAT_VALIDITY`, `GREYCAT_LOG`, `GREYCAT_VERSION`, `GREYCAT_EXPLORER_VERSION`, `GREYCAT_ARCH` and `GREYCAT_TEST_ALLOW_UNLISTED_CHECKSUM` (tests only).

</details>

## The launcher contract

<details>
<summary>Files, reserved names and storage layout</summary>

The launcher is the set of scripts in `deploy/launcher/`: `build.sh`, `install_greycat.sh` and `greycat_checksums.txt` for the build; `run.sh`, `lock.sh`, `alive.sh` and `switch.sh` for start-up; `warmup.sh` for the warm-up.
A server folder holds them in `scripts/`, with `project.sh`, which turns the `PROGRAM_*` settings into `PROJECT_*` declarations.

A program holds none of these names: `scripts/`, `bin/`, `lib/std/`, `lib/explorer/`, `lib/installed`, `gcdata`, `gcdata.*`, `store`, `webroot/ready`, `files` and `.env`. GreyCat serves `webroot/` to anyone.

Everything the launcher writes lies in `GC_STORE_DIR`, the database in `GC_STORE_DIR/gcdata`. Mount the persistent volume on `GC_STORE_DIR` or above it, never on `gcdata` alone.

</details>

## Restore

`GC_MAINTENANCE=restore` with `GC_RESTORE_URL` restores the archive into an empty store, then exits without serving. The exit code tells nothing: read `GC_STORE_DIR/maintenance.log`. Find the last `restore: downloading` line, then read the last line starting with `restore` after it, leaving aside `restore refused` lines.

| Last line | Meaning |
|---|---|
| `restore: finished` | Done. Remove both settings and start again. |
| `restore: the restored database is in …` | In place, but a later step failed: do what the line says. |
| `restore failed: …` | Nothing in place. After `restore failed: the lock no longer belongs to this instance after the rename`, it is in place but another instance may hold the store. |
| `restore: download failed`, `restore: download stopped before it finished` | Nothing in place. |
| `restore: downloading` or `restore: … started`, with no end line | Stopped: nothing in place. Remove `gcdata.restoring`, then start again. |

## The storage lock

Two GreyCat instances writing to one store corrupt it. `run.sh` holds a lease, the folder `instance.lock` in `GC_STORE_DIR` (`lock.sh`): each heartbeat, every `GC_LOCK_HEARTBEAT_SECONDS` (1 s by default), creates the next numbered entry. A second instance waits until the last entry is older than `GC_LOCK_EXPIRY_SECONDS` (90 s by default), on the volume's clock. An instance that finds another instance's entry kills its GreyCat at once.

The lock is a safety net: run one instance, and stop the old one before starting the new one. A machine frozen longer than the expiry, or a jump forward of the volume's clock, can let two instances write for about one heartbeat interval.

## Compaction

`GC_MAINTENANCE=defrag` compacts the store with `greycat defrag` before GreyCat starts, then serves. Take a backup first, and remove the setting afterwards.

The compaction writes into the live database. `run.sh` writes `GC_STORE_DIR/gcdata.compacting` first and removes it only once the compaction has succeeded. A compaction that is killed leaves it behind: the database may be half compacted, and while the file exists, only a start with `GC_MAINTENANCE=defrag` goes ahead; any other start, and a restore, stop. The reason is in `GC_STORE_DIR/maintenance.log`.
