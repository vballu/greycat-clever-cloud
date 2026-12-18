# GreyCat on a Linux application

This page is for anyone who deploys GreyCat on a Clever Cloud Linux application: it gives the command, the settings and what to do when something fails.

The module creates:

- the application `<name>-greycat`, one instance that builds the program and serves GreyCat on port 8080;
- the FS Bucket `<name>-store`, which holds the data;
- the Network Group `<name>-network`, for private access;
- with `backup`, a backup application and a Cellar add-on ([Backups](docs/backups.md)).

## Deploy

```bash
cd deploy/linux/standalone
cp terraform.tfvars.example terraform.tfvars   # organisation, code (repository and commit)
export TF_VAR_clever_token=... TF_VAR_clever_secret=... TF_VAR_state_passphrase=...
tofu init
tofu apply
```

`standalone/` runs `examples/hello` unless `program` says otherwise; its defaults are under [Settings](#settings). The root [README](../../README.md) shows how to read the token and secret. To use the module from your own root, copy `module "linux"` from `examples/hello/main.tf`. The calling root configures the `clevercloud`, `random` and `external` providers.

| Tool | Version |
|---|---|
| OpenTofu | 1.10.0 or later |
| Python | 3.13 or later |
| git | 2.34 or later |
| ssh-keygen | OpenSSH 8.1 or later |
| curl | 7.75 or later |

## Settings

The defaults below are the module's. `standalone/` sets the example's in their place: `program = { folder = "examples/hello" }`, `accounts = { sensor = "sensor", reader = "reader" }`, `admin_role = "reader"`, a `launcher` that declares the prefix `SENSORS_` and the range of `SENSORS_VALUE_MAX`, and `program_settings = { SENSORS_VALUE_MAX = "1000" }`.

| Variable | Default | Meaning |
|---|---|---|
| `organisation`, `clever_token`, `clever_secret` | required | The organisation, and the credentials of `clever login`. |
| `code` | required | `{ repository, commit }` to deploy. `version` requires a release tag signed by a key of `signers`. |
| `program` | required | `{ folder = "examples/hello" }`, or `{ repository, commit, folder }` for a program kept elsewhere. |
| `accounts` | `{}` | `{ <account> = "<role>" }`. Each gets a generated password. |
| `admin_role` | required | The role of `admin`. Pick the smallest one the operator needs. |
| `launcher`, `program_settings` | `{}` | What the program declares to the [launcher](../launcher/README.md), and the settings it reads. |
| `greycat_settings` | `{}` | Extra `GC_*` and `GREYCAT_*` settings. |
| `name`, `region` | `greycat`, `par` | Name prefix (never change it later) and region. |
| `greycat_flavor`, `greycat_cache` | `S`, `1GB` | Instance size and GreyCat's cache. |
| `force_destroy_data` | `false` | Allows destroy to delete the data. |

<details>
<summary>Other settings</summary>

| Variable | Default | Meaning |
|---|---|---|
| `start_check` | none | A function that returns `registrations: complete` once `main` has registered everything. |
| `network_group` | `{}` (created) | `{ id = "..." }` to reuse one, `null` for none. |
| `public_domain` | none | A public HTTPS domain. |
| `greycat_build_flavor` | the larger of `S` and `greycat_flavor` | Build size. GCL tests run out of memory on `XS`. |
| `program_authentication`, `code.authentication` | none | Read tokens for private repositories. |
| `backup`, `backup_repository_*`, `restic_release` | off | [Backups](docs/backups.md). |

`variables.tf` describes every field and its checks.

</details>

Outputs: `greycat_private_url` (and `greycat_url` with a public domain), `admin_password` and `account_passwords` (sensitive), `applications` (the application IDs), `restic_password`, and what was deployed, for an extension to reuse.

## Destroy

```bash
tofu apply -var force_destroy_data=true
tofu destroy -var force_destroy_data=true
```

Without `force_destroy_data` at the last apply, destroy deletes nothing.

## Troubleshooting

| Symptom | What to do |
|---|---|
| The plan stops on the commit or the tag. | See the [checks](docs/how-it-works.md#checks-before-deployment). |
| The build fails. | Read `clever logs --app <ID>`. Check the program against [what it must hold](docs/how-it-works.md). |
| A failed start takes a long time to show. | Read the log, run `clever cancel-deploy --app <ID>`, then cancel any deployment the platform restarts (`clever activity --app <ID>`). |
| Apply fails after a change of `name`. | The provider cannot rename a Network Group. Keep the original name. |
| A setting set by hand disappears. | Each apply resets them. Use `greycat_settings`. |
| A plan shows the Cellar key secret of the backups. | The state was made with `terraform_data.backup_emptying`, which kept it in clear. Before the next apply, drop it from the state: `tofu state rm '<module>.terraform_data.backup_emptying[0]'`, `<module>` being the address of this module, such as `module.linux[0]`. If an output that holds it was kept, such as the log of a job, renew the key in the Cellar add-on, then replace the step as below. |
| Destroy cannot empty the backup bucket: Cellar refuses the key. | The emptying step keeps the Cellar key it was made with. After a new key, drop it from the state, `tofu state rm '<module>.terraform_data.backup_bucket_emptying[0]'`, then run `tofu apply`: no step runs, and the new step keeps the new key. |

More: [How it works](docs/how-it-works.md), [Operations](docs/operations.md), [Backups](docs/backups.md), [Restore](docs/restore.md).
