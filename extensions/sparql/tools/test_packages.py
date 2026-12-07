"""The Python packages of the tools: pinned versions, hashes in uv.lock, and the Oxigraph version of the tests."""
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).parent


def test_the_oxigraph_version_is_pinned_and_is_the_one_the_tests_run_with():
    """Oxigraph writes the form of the values that the bulk sort stores: a different version in production from the
    one in the tests may write them differently. The version is pinned, and the tests run with it."""
    import pyoxigraph
    pinned = re.search(r'"pyoxigraph==([0-9.]+)"', (HERE / "pyproject.toml").read_text()).group(1)
    assert pyoxigraph.__version__ == pinned


def test_the_task_packages_are_pinned_and_checked_by_their_hashes():
    """The tools run with the production secrets: no package is downloaded for them without a version and a hash.
    The packages are those of pyproject.toml, at pinned versions, installed by `uv run --locked` from uv.lock, which
    carries the SHA-256 hash of each: uv checks it on installation. `uv run --with` checks no hash (uv 0.13.9
    included)."""
    project = (HERE / "pyproject.toml").read_text()
    wanted = re.findall(r'"([a-z0-9-]+)==[0-9.]+"', project)
    assert sorted(wanted) == ["boto3", "pyoxigraph"]
    lock = (HERE / "uv.lock").read_text()
    for block in lock.split("[[package]]")[1:]:
        name = re.search(r'^name = "([^"]+)"', block, re.M).group(1)
        if 'source = { virtual = "." }' in block:
            continue
        assert re.search(r'hash = "sha256:[0-9a-f]{64}"', block), f"{name} has no hash in uv.lock"
    done = subprocess.run(["uv", "lock", "--check"], cwd=HERE, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
