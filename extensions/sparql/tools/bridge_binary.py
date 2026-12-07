"""The optimised bridge binary that the integration tests start, and the check that it is up to date.

The tests start `target/release/oxigraph-bridge` without rebuilding it: after a merge, they would test an old binary
without any warning. A binary older than the newest file of `src/`, `Cargo.toml` or `Cargo.lock` therefore fails the
test, with the command that rebuilds it.
"""
from pathlib import Path

import pytest

CRATE = Path(__file__).resolve().parent.parent / "bridge"
BRIDGE = CRATE / "target" / "release" / "oxigraph-bridge"


def stale(binary=BRIDGE, crate=CRATE):
    """The failure text if `binary` is older than a source file of the bridge, otherwise None."""
    sources = [path for path in (crate / "src").rglob("*") if path.is_file()]
    sources += [crate / name for name in ("Cargo.toml", "Cargo.lock") if (crate / name).exists()]
    if not sources:
        return None
    newest = max(sources, key=lambda path: path.stat().st_mtime)
    if binary.stat().st_mtime >= newest.stat().st_mtime:
        return None
    return (f"the bridge binary ({binary}) is older than {newest.relative_to(crate)}: it does not test the code of "
            f"the repository. Rebuild it: cargo build --release in {crate}")


def ready(binary=BRIDGE, crate=CRATE):
    """Skips the test if the bridge is not built; fails it if its binary is older than its sources."""
    if not binary.exists():
        pytest.skip("the bridge is not built: cargo build --release in ../bridge")
    refused = stale(binary, crate)
    if refused:
        pytest.fail(refused, pytrace=False)
