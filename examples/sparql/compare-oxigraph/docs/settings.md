# Settings

For anyone configuring the Oxigraph server: the variables of `examples/terraform.tfvars` and the outputs. `variables.tf` describes every field and range.

| Variable | Default | Effect |
|---|---|---|
| `organisation` | required | `orga_...`, or `user_...` for a personal space. |
| `code` | required | `{ repository, commit }`, optional `version` (a signed tag, needs `signers`) and `authentication`. |
| `signers` | none | Keys allowed to sign the tags, in the allowed signers format of `ssh-keygen`. Required with `code.version`, unused without it. |
| `clever_token`, `clever_secret`, `state_passphrase` | required | Environment variables only. |
| `name`, `region` | `oxigraph`, `par` | Resource name prefix and region. |
| `network_group` | `{}` | `{}`: a new group. `{ id = "ng_..." }`: an existing one. `null`: none. |
| `public_access` | `false` | Public HTTPS domain, behind the password. |
| `oxigraph_domain` | `<name>-<random>.cleverapps.io` | Public domain. |
| `oxigraph_release` | 0.5.13 | A 0.5.x version and its SHA-256. |
| `oxigraph_flavor` | `XS` | Instance size. Larger stores need more. |
| `start_seconds` | `120` | Longest wait for Oxigraph to answer, 10 to 3600. |
| `writable` | `false` | Read-write store. Refused with `backup`. |
| `union_default_graph` | `false` | The default graph is the union of all graphs. |
| `query_page` | `false` | Relays the query page. Refused with `public_access`. |
| `username` | `reader` | Account of the gate. |
| `cellar` | none | `{ id, bucket }` of an existing Cellar add-on. Never emptied. |
| `dedicated_cellar` | `false` | Creates a Cellar add-on and bucket for this installation. Emptied on destroy. |
| `load` | none | `{ sources = [{ graph, source }], optimize = true, step_hours = 6 }`. Needs `cellar`. |
| `backup` | off | `interval_hours`, `keep_daily`, `keep_weekly`, `keep_monthly`, `check_interval_hours`, `max_age_hours` (required); `send_timeout_hours` (6), `compression` (`auto`), `repository`. |
| `backup_repository_key_id`, `backup_repository_key_secret`, `backup_repository_password` | none | Keys of `backup.repository`, and the password of an existing repository there. |
| `restic_release` | 0.20.0 | restic version and its SHA-256. |
| `force_destroy_data` | `false` | Lets destroy delete the store. Takes effect at the next `apply`. |

| Output | Value |
|---|---|
| `oxigraph_url` | Public address, with `public_access`. |
| `private_url` | Address in the Network Group, port 8080. |
| `username`, `password` | The gate's account (password is sensitive). |
| `restic_password`, `restic_repository` | The backup key (sensitive) and repository address with `backup.repository`. |
| `oxigraph_application`, `fsbucket`, `network_group` | Resource IDs. |
| `cellar_bucket`, `cellar_access` | The dedicated bucket, and its host and keys (sensitive). |
