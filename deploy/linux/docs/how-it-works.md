# How it works

This page is for anyone who writes a program for the Linux module: it lists what a program must hold and what the module checks before it deploys.

## What a program must hold

A program is a folder with a `project.gcl`. `examples/hello` is the smallest one. It needs:

- `@library("std", ...)` and `@library("explorer", ...)` at versions listed in `deploy/launcher/greycat_checksums.txt`, or its own checksums file (`launcher.checksums_file`);
- at least one GCL test, all passing, or the build stops;
- a `@role` for the role of each account in `accounts`;
- none of the names the [launcher](../../launcher/README.md) reserves, `scripts/` included (put hooks in `hooks/`, for example);
- settings under its own prefixes, never `GC_`, `GREYCAT_`, `PROJECT_`, `LOCK_`, `CC_`, `INSTANCE_`, `APP_`, `PROGRAM_`, `SCENARIO_`, `BACKUP_`, `RESTIC_` or `CELLAR_`, and no `*_TEST*` setting;
- nothing private and no symbolic link in `webroot/`, which GreyCat serves to anyone.

GreyCat keeps serving when `main` raises an error. Set `start_check` to a function that returns `registrations: complete`, and the launcher stops the start unless it gets that answer within `GC_START_TIMEOUT_SECONDS`.

## Checks before deployment

The plan stops unless:

1. the checkout that runs OpenTofu is at `code.commit`, with no uncommitted change;
2. a branch or a tag of `code.repository` points to `code.commit`;
3. with `code.version`, that tag is annotated, signed by a key of `signers`, and points to `code.commit`.

A program kept elsewhere is fetched at `program.commit` and checked again at each start. Read tokens never go on a command line.

## Build and start

`clevercloud/build.sh` assembles the program and the launcher into `server/`, installs GreyCat from checked archives, and runs the GCL tests. `clevercloud/greycat.sh` checks the instance, the passwords and the FS Bucket mount, then starts the launcher with the data in `store/`. A scheduled job, `clevercloud/cron.sh`, runs the [backups](backups.md) every 10 minutes.
