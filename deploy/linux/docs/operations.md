# Operations

This page is for anyone who runs an installation of the Linux module: updates, logs and access. See also [Backups](backups.md), [Restore](restore.md) and [Troubleshooting](../README.md#troubleshooting).

| Task | How |
|---|---|
| Deploy a new version | Set `code.commit` (or `program.commit`) to the new commit, then `tofu apply`. |
| Roll back | Deploy the previous commit. If a newer version already wrote the store, [restore](restore.md) a backup. |
| Read the logs | `clever logs --app <ID>`, with the IDs from `tofu output applications`. |
| Open a shell | `clever ssh --app <ID>`, then `cd "$APP_HOME/deploy/linux"`. |
| Open GreyCat's Explorer | Join the Network Group as a WireGuard peer (`clever ng`), then open `<private address>:8080/explorer/` as `admin`. |
| Detect drift | `tofu plan -detailed-exitcode` returns 2. |

`greycat_settings` refuses the settings the module sets itself (`GC_STORE_DIR`, `GC_CACHE`, `GC_ADMIN_ROLE`, `GC_PORT`, every `*_PASSWORD`), test settings, and a `GC_RESTORE_URL` that is not `file://`. These settings are not secret: `clever env` shows them.

## Health check

A deployment passes once `/ready` answers 200: the launcher writes it once every account is set up. While `greycat_settings` holds `GC_MAINTENANCE`, the platform checks `/` instead, and the outcome is in `store/maintenance.log`.
