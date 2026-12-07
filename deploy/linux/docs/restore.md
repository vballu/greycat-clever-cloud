# Restore

This page is for anyone who must put a backup snapshot back in place of the GreyCat store of the Linux module: it gives the steps and what to do when one fails.

GreyCat is unavailable from step 2 until step 5. Run the commands on the store from the backup application, which mounts the same FS Bucket: `clever ssh --app <ID of backup>`, then `cd "$APP_HOME/deploy/linux"`. The archive holds the store's root token: never copy it to a workstation.

## Steps

1. List the snapshots with `clevercloud/restic.sh snapshots --tag greycat-backup`, then dump one:

   ```bash
   umask 077
   clevercloud/restic.sh dump <snapshot> /greycat.gcbkp > store/restore-requested.gcbkp
   ```

   Its SHA-256 must match the snapshot's `sha256:` tag. Otherwise, remove the file and dump again.

2. Stop GreyCat (`clever stop --app <ID of GreyCat>`) and set the store aside, since the launcher restores only into an empty store:

   ```bash
   if [ ! -e store/gcdata.before-restore ]; then
     mv store/gcdata store/gcdata.before-restore
   elif [ -z "$(ls -A store/gcdata 2>/dev/null)" ]; then
     echo "store/gcdata is empty or absent: store/gcdata.before-restore holds the store set aside by an earlier attempt. Keep it, and go on to step 3."
   else
     echo "store/gcdata holds data, and store/gcdata.before-restore is left by an earlier restore: check it, remove it as in step 6 once it is no longer needed, then run this block again."
   fi
   ```

   If `store/initialised` is missing (GreyCat never started), do not start GreyCat before step 3: it would serve an empty store.

3. In `greycat_settings`, set `GC_MAINTENANCE = "restore"` and `GC_RESTORE_URL = "file://<APP_HOME of GreyCat>/deploy/linux/store/restore-requested.gcbkp"`, then `tofu apply`. GreyCat starts, restores the archive and exits without serving.

4. In `store/maintenance.log`, find the last `restore: downloading` line, then read the last line starting with `restore` after it, leaving aside `restore refused` lines. Only `restore: finished` means success: go to step 5.

   <details>
   <summary>Other outcomes</summary>

   - `restore refused` with no `restore: downloading` before it: nothing started. The line says why (store not set aside, or `store/gcdata.restoring` left behind: remove it).
   - `restore: the restored database is in …`: do what the line asks, then go to step 5.
   - `restore failed: the lock no longer belongs to this instance after the rename`: stop GreyCat, check `clever activity` for another deployment, then go to step 5.
   - Any other `restore failed: …`, `restore: download failed` (check `GC_RESTORE_URL`), `restore: download stopped before it finished`, or a `restore: downloading` or `restore: … started` line with no end line: nothing is in place. Remove `store/gcdata.restoring`, cancel any running deployment (`clever cancel-deploy`), and go back to step 3.

   To give up instead, with GreyCat stopped:

   ```bash
   rm -rf store/gcdata.restoring
   if [ -e store/gcdata ]; then rmdir store/gcdata; fi && mv store/gcdata.before-restore store/gcdata
   ```

   Then remove the two settings and `tofu apply`.

   </details>

5. Right away, remove `GC_MAINTENANCE` and `GC_RESTORE_URL`, then `tofu apply`. Otherwise the platform restarts GreyCat on its own after a few minutes, which logs a harmless `restore refused`. If an earlier deployment is still in progress, run `clever cancel-deploy`, then `clever restart --app <ID of GreyCat>`.

6. Once you have checked the data, remove `store/restore-requested.gcbkp` and `store/gcdata.before-restore`.

## Restore from an S3 bucket of your own

With `backup.repository`, a new installation can restore an old one's snapshots. Give it a different `name`, the same `repository` with `prefix` set to the old folder (the old `name` by default), its own keys, and the old `restic_password` as `backup_repository_password`. Then follow the steps above with `--host <old name>` added to `snapshots`. Remove the old snapshots later with `clevercloud/restic.sh forget --prune <snapshot ID>…`.
