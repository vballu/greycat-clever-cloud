# shellcheck shell=bash disable=SC2034
# Sourced by prerun.sh, run.sh and backup.sh: what the three scripts share, declared once.
# The file has no shebang, as it is never run on its own: the first line tells shellcheck it is bash. Its variables
# are read by the scripts that source it, so shellcheck sees them as unused here: SC2034 is turned off in this file.

# The tools of the instance, outside the repository: Oxigraph, uv, Python and its packages, restic, and the state of
# the backup. The tests alone set OXIGRAPH_TEST_TOOLS, to install them in a folder of their own.
OXIGRAPH_TOOLS="${OXIGRAPH_TEST_TOOLS:-$HOME/.oxigraph}"

# Where Oxigraph listens, on the instance only: the gate relays every request to it.
OXIGRAPH_LOCAL_ADDRESS="127.0.0.1:7878"

# The port of the platform, on which it reaches the application: the gate, and the placeholder during a long step.
# The module declares it once too, as local.platform_port, in the address of the gate inside the Network Group.
PLATFORM_PORT=8080

# The folder of the FS Bucket, in this module folder, from which run.sh and backup.sh start: main.tf mounts the bucket
# there (local.mount, CC_FS_BUCKET, a path from the root of the repository). The store is its store/ folder.
OXIGRAPH_MOUNT="data"

# mounted FOLDER: stops unless FOLDER is a mount point. Without the FS Bucket, Oxigraph would serve, and the backup
# would send, a store on the local disk of the instance, lost at the next deployment.
mounted() {
  command -v mountpoint > /dev/null || { echo "ERROR: mountpoint is missing: the FS Bucket mount cannot be checked" >&2; exit 1; }
  mountpoint -q "$1" || {
    echo "ERROR: $1 is not a mount point: the FS Bucket is not mounted (CC_FS_BUCKET, and the bucket linked to the application)" >&2
    exit 1
  }
}

# The releases of uv and of Python, and the SHA-256 of the uv archive for linux x86_64, from its release page:
# declared here alone. prerun.sh installs them on the instance.
# They are part of the module code, and change with it: no module variable sets them.
UV_VERSION="0.13.10"
UV_SHA256="bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c"
PYTHON_VERSION="3.15.2"
