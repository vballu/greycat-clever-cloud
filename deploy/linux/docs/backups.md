# Backups

This page is for anyone who runs the Linux module and wants backups: it shows how to turn them on.

GreyCat writes a full archive of its store on a schedule. A backup application sends it, encrypted by restic, to a Cellar add-on that the module creates, or to your own S3 bucket. [Restore](restore.md) puts a snapshot back.

## Turn backups on

Backups are off by default. Every value is your choice:

```hcl
backup = {
  interval_hours       = 6     # hours between two full archives
  keep_daily           = 7     # restic retention
  keep_weekly          = 4
  keep_monthly         = 6
  check_interval_hours = 24    # hours between two checks of 5 % of the data
  max_age_hours        = 18    # alert after this age of the last snapshot
}
```

Then keep the password: `tofu output -raw restic_password`. Without it, nobody can read the backups.

Each snapshot costs about half an archive, so the retention drives the cost.

<details>
<summary>Optional fields</summary>

| Field | Default | Meaning |
|---|---|---|
| `send_timeout_hours` | `6` | Stops the send of one archive, or a `clevercloud/restic.sh` command, after this many hours. |
| `flavor` | `nano` | The backup application's size. |
| `compression` | `auto` | `auto`, `max` or `off`. Snapshots are always encrypted. |
| `repository` | none | Your own S3 bucket (below). |

</details>

## Alerts

| Log line | What to do |
|---|---|
| `ALERT backup too old` | No snapshot within `max_age_hours`. Read the backup application's log. If every round stops at the timeout, raise `send_timeout_hours`. |
| `ALERT backup in the future` | The clock went back. The line gives the command to run once it is right. |

## Use your own S3 bucket

Create the bucket, then:

```hcl
backup = {
  # ... the settings above
  repository = {
    endpoint = "https://s3.example.test"
    bucket   = "greycat-backups"
    prefix   = "restic"            # optional; defaults to the installation's name
  }
}
```

```bash
export TF_VAR_backup_repository_key_id=... TF_VAR_backup_repository_key_secret=...
export TF_VAR_backup_repository_password=...     # only for a repository that already exists
```

Give each installation its own key, limited to its folder. Destroy never deletes your bucket.

<details>
<summary>Move an existing installation to your own bucket</summary>

Adding `repository` deletes the module's Cellar add-on and its snapshots.

1. Restore or copy (`restic copy`) the snapshots you still need.
2. `tofu apply` with `force_destroy_data = true`, still without `repository`.
3. Add `repository` and its keys, then `tofu apply`.
4. Set `force_destroy_data` back to `false`, then `tofu apply`.

</details>
