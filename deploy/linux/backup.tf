# Scheduled backups, off by default (backup = null). Two halves that share no secret:
#   - the GreyCat application makes a full archive (backup_full) every backup.interval_hours, in store/backups on the
#     FS Bucket, and writes its SHA-256 checksum once it is complete;
#   - the backup application mounts the same FS Bucket, encrypts the most recent complete archive with restic into a
#     Cellar add-on of its own, or into the S3 bucket of backup.repository, applies the retention, checks the
#     repository and reports the age of the last snapshot.
# GreyCat never holds the S3 keys or the restic password; the backup application never holds a GreyCat account.

locals {
  # The module creates the Cellar add-on, its bucket and their guards only without backup.repository.
  backup_cellar     = var.backup != null && try(var.backup.repository, null) == null
  backup_repository = try(var.backup.repository, null)
  restic_password   = var.backup == null ? null : coalesce(var.backup_repository_password, random_password.restic[0].result)
  restic_repository = (
    var.backup == null ? null :
    local.backup_cellar ? "s3:https://${clevercloud_cellar.backup[0].host}/${clevercloud_cellar_bucket.backup[0].id}/restic" :
    # Without a prefix, the folder named after the installation: two installations on one bucket never share a
    # repository by chance, where each would prune the snapshots of the other.
    "s3:${local.backup_repository.endpoint}/${local.backup_repository.bucket}/${coalesce(local.backup_repository.prefix, var.name)}"
  )

  backup_environment = var.backup == null ? {} : merge(
    {
      SCENARIO_ROLE = "backup"
      SCENARIO_NAME = var.name

      CC_FS_BUCKET = "/deploy/linux/store:${clevercloud_fsbucket.store.host}"

      RESTIC_VERSION    = var.restic_release.version
      RESTIC_SHA256     = var.restic_release.sha256
      RESTIC_REPOSITORY = local.restic_repository
      RESTIC_PASSWORD   = local.restic_password

      BACKUP_COMPRESSION          = var.backup.compression
      BACKUP_KEEP_DAILY           = tostring(var.backup.keep_daily)
      BACKUP_KEEP_WEEKLY          = tostring(var.backup.keep_weekly)
      BACKUP_KEEP_MONTHLY         = tostring(var.backup.keep_monthly)
      BACKUP_CHECK_INTERVAL_HOURS = tostring(var.backup.check_interval_hours)
      BACKUP_MAX_AGE_HOURS        = tostring(var.backup.max_age_hours)
      BACKUP_SEND_TIMEOUT_HOURS   = tostring(var.backup.send_timeout_hours)
    },
    # cellar: the Cellar add-on is linked to the application, and its keys reach it as CELLAR_ADDON_KEY_ID and
    # CELLAR_ADDON_KEY_SECRET. s3: the bucket of backup.repository, with the keys of the module variables.
    local.backup_cellar ? {
      BACKUP_DESTINATION = "cellar"
      } : {
      BACKUP_DESTINATION   = "s3"
      BACKUP_S3_KEY_ID     = var.backup_repository_key_id
      BACKUP_S3_KEY_SECRET = var.backup_repository_key_secret
    },
    try(local.backup_repository.region, null) == null ? {} : { BACKUP_S3_REGION = local.backup_repository.region },
  )
}

# The key of the restic repository, unless backup_repository_password gives the key of an existing one. Lost, the
# repository cannot be read: read it with tofu output -raw restic_password and keep it in a password manager.
# It is generated even when backup_repository_password is given, and then left unused: generated only without it, it
# would change, and lock the repository out, on the day that backup_repository_password is removed.
resource "random_password" "restic" {
  count   = var.backup == null ? 0 : 1
  length  = 48
  special = false
}

resource "clevercloud_cellar" "backup" {
  count  = local.backup_cellar ? 1 : 0
  name   = "${var.name}-backup"
  region = var.region
}

# The bucket of the restic repository. restic does not create it: on a missing bucket it retries without end. Bucket
# names are shared by every Cellar user, hence the random suffix.
resource "clevercloud_cellar_bucket" "backup" {
  count     = local.backup_cellar ? 1 : 0
  id        = "${var.name}-backup-${local.suffix}"
  cellar_id = clevercloud_cellar.backup[0].id
}

# The Cellar add-on holds every backup. Like the guards of main.tf, a pair: destroy fails unless force_destroy_data was
# true. A bucket of backup.repository belongs to the installation, not to the module: the module never empties or
# deletes it.
resource "terraform_data" "backup_guard" {
  count            = local.backup_cellar ? 1 : 0
  triggers_replace = [clevercloud_cellar.backup[0].id, clevercloud_cellar_bucket.backup[0].id]
  input            = tostring(var.force_destroy_data)

  # Created before the backup application, which depends on it, so it exists before any snapshot is written. Destroyed
  # after that application and before the emptying step: nothing is emptied when the guard refuses.
  depends_on = [random_password.restic, terraform_data.backup_bucket_emptying]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'GreyCat backups kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}

# Created after the backup application, which it depends on: turning backups off, or destroy, reaches it first and
# stops before the backup application is deleted.
resource "terraform_data" "backup_application_guard" {
  count = local.backup_cellar ? 1 : 0
  input = tostring(var.force_destroy_data)

  depends_on = [clevercloud_linux.backup]

  provisioner "local-exec" {
    when    = destroy
    command = "[ \"$FORCE_DESTROY\" = true ] || { echo 'GreyCat backups kept: set force_destroy_data = true and run apply before destroy' >&2; exit 1; }"
    environment = {
      FORCE_DESTROY = self.input
    }
  }
}

# On destroy, empties the backup bucket, only when force_destroy_data is true: Cellar refuses to delete a bucket that
# holds data. The backup application depends on this step, so it is deleted first and stops writing before the bucket
# is emptied. Replaced with the Cellar add-on or its bucket, as backup_guard.
#
# No secret goes in input: OpenTofu copies input to output, which it never marks sensitive, so that a plan that
# replaces, removes or changes the resource would show it. The destroy step reads its own values only (self): the key
# secret waits there in triggers_replace, which OpenTofu keeps marked sensitive. A new secret alone changes nothing
# (ignore_changes); after a new key of the same add-on, the step is dropped from the state, then applied again
# (README.md), never replaced: its replacement runs the emptying.
resource "terraform_data" "backup_bucket_emptying" {
  count = local.backup_cellar ? 1 : 0
  triggers_replace = {
    key        = [clevercloud_cellar.backup[0].id, clevercloud_cellar_bucket.backup[0].id]
    key_secret = sensitive(clevercloud_cellar.backup[0].key_secret)
  }
  input = {
    host          = clevercloud_cellar.backup[0].host
    key_id        = clevercloud_cellar.backup[0].key_id
    bucket        = clevercloud_cellar_bucket.backup[0].id
    force_destroy = tostring(var.force_destroy_data)
    scripts       = "${path.module}/scripts"
  }

  lifecycle {
    ignore_changes = [triggers_replace.key_secret]
  }

  provisioner "local-exec" {
    when    = destroy
    command = "python3 \"$SCRIPTS/stack.py\" empty-bucket"
    environment = {
      SCRIPTS           = self.input.scripts
      CELLAR_HOST       = self.input.host
      CELLAR_KEY_ID     = self.input.key_id
      CELLAR_KEY_SECRET = self.triggers_replace.key_secret
      BUCKET            = self.input.bucket
      FORCE_DESTROY     = self.input.force_destroy
    }
  }
}

# A state may hold backup_emptying, the same step with the key secret in input: forgotten, never destroyed, so that its
# emptying never runs. The README tells how to drop it from the state before the apply, so that no plan shows it.
removed {
  from = terraform_data.backup_emptying

  lifecycle {
    destroy = false
  }
}

resource "clevercloud_linux" "backup" {
  count              = var.backup == null ? 0 : 1
  name               = "${var.name}-backup"
  description        = "Backups of GreyCat"
  region             = var.region
  smallest_flavor    = var.backup.flavor
  biggest_flavor     = var.backup.flavor
  min_instance_count = 1
  max_instance_count = 1

  vhosts = []

  # The FS Bucket, read through its mount; the Cellar add-on, when the module creates it.
  dependencies = concat([clevercloud_fsbucket.store.id], clevercloud_cellar.backup[*].id)

  build_command = "./deploy/linux/clevercloud/build.sh"
  run_command   = "./deploy/linux/clevercloud/backup.sh"

  environment = local.backup_environment

  depends_on = [terraform_data.backup_bucket_emptying, terraform_data.backup_guard, terraform_data.data_guard]

  deployment {
    repository           = local.code.repository
    authentication_basic = local.code_authentication
    commit               = local.source_commit
  }
}

resource "terraform_data" "backup_single_instance" {
  count            = var.backup == null ? 0 : 1
  triggers_replace = [clevercloud_linux.backup[0].id]

  provisioner "local-exec" {
    command = "python3 \"$SCRIPTS/stack.py\" single-instance"
    environment = {
      SCRIPTS       = "${path.module}/scripts"
      CLEVER_TOKEN  = var.clever_token
      CLEVER_SECRET = var.clever_secret
      ORGANISATION  = var.organisation
      APP_ID        = clevercloud_linux.backup[0].id
    }
  }
}
