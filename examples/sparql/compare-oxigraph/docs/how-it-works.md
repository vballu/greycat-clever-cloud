# How it works

For anyone who changes the module: what runs on the application, the pinned tools, and the tests.

## On the application

- `clevercloud/prerun.sh` downloads Oxigraph, uv, Python, the loader's packages and, with backups, restic. Each is checked against its pinned checksum or hash.
- `clevercloud/run.sh` checks that `data/` is the FS Bucket mount, loads the datasets, then starts Oxigraph on `127.0.0.1:7878` and the gate on port 8080.
- `clevercloud/backup.sh` runs every 10 minutes from the repository's scheduled job (`deploy/linux/clevercloud/cron.sh`).
- Zero-downtime deployment is off, so two Oxigraph servers never open the store at once.
- The gate (`gate.py`) checks the password, then relays requests without the `Authorization` header. `GET /` answers without a password for the health check. It caps bodies at 64 MiB and connections at 64, and cuts slow or silent clients.

## Pinned tools

| Tool | Version | Pinned in |
|---|---|---|
| Oxigraph | 0.5.13 | `oxigraph_release` (`variables.tf`) |
| uv | `UV_VERSION` | `clevercloud/common.sh`, with the checksum of its archive |
| Python | `PYTHON_VERSION` | `clevercloud/common.sh` |
| boto3 and its dependencies | `requirements.txt` | `clevercloud/requirements.txt`, compiled with hashes from `requirements.in` |
| restic | 0.20.0 | `restic_release` (`variables.tf`) |

To update the Python packages:

```bash
cd clevercloud
uv pip compile requirements.in --generate-hashes --python-version 3.15 \
  --python-platform x86_64-unknown-linux-gnu --no-header -o requirements.txt
```

## Tests

Offline: no Clever Cloud call, nothing created.

```bash
tofu fmt -check -recursive
tofu init -backend=false && tofu test
(cd examples && tofu init -backend=false && tofu test)
uv run --no-project --python 3.15 --with pytest==9.2.0 --with pytest-timeout==2.4.0 \
  --with pytest-xdist==3.8.0 --with pyoxigraph==0.5.13 --with-requirements clevercloud/requirements.txt \
  pytest -n 4 -x -ra --timeout=30 tests
```
