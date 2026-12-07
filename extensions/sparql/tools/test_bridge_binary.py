"""The check of the bridge binary started by the integration tests (`bridge_binary.py`).

Without it, the integration tests could run a binary older than the sources after a merge."""
import os

import pytest

import bridge_binary


@pytest.fixture
def crate(tmp_path):
    (tmp_path / "src" / "shared").mkdir(parents=True)
    for name in ("src/main.rs", "src/shared/mod.rs", "Cargo.toml", "Cargo.lock"):
        (tmp_path / name).write_text("")
    (tmp_path / "target" / "release").mkdir(parents=True)
    binary = tmp_path / "target" / "release" / "oxigraph-bridge"
    binary.write_text("")
    for path in (tmp_path / "src" / "main.rs", tmp_path / "src" / "shared" / "mod.rs", tmp_path / "Cargo.toml", tmp_path / "Cargo.lock"):
        os.utime(path, (1_000, 1_000))
    os.utime(binary, (2_000, 2_000))
    return tmp_path, binary


def test_a_binary_newer_than_every_source_is_used(crate):
    root, binary = crate
    assert bridge_binary.stale(binary, root) is None
    bridge_binary.ready(binary, root)


@pytest.mark.parametrize("touched", ["src/main.rs", "src/shared/mod.rs", "Cargo.lock", "Cargo.toml"])
def test_a_binary_older_than_a_source_fails_the_test_and_says_how_to_rebuild(crate, touched):
    root, binary = crate
    os.utime(root / touched, (3_000, 3_000))
    said = bridge_binary.stale(binary, root)
    assert touched in said and "cargo build --release" in said
    with pytest.raises(pytest.fail.Exception, match="is older than"):
        bridge_binary.ready(binary, root)


def test_a_missing_binary_skips_the_test(crate):
    root, binary = crate
    binary.unlink()
    with pytest.raises(pytest.skip.Exception):
        bridge_binary.ready(binary, root)


def test_every_integration_module_that_starts_the_bridge_checks_the_binary():
    """The modules that start the bridge binary all go through this check."""
    here = bridge_binary.CRATE.parent / "tools"
    starting = [path for path in sorted(here.glob("test_integration_*.py")) if '"target" / "release"' in path.read_text()]
    assert len(starting) >= 3
    for path in starting:
        text = path.read_text()
        assert "bridge_binary.ready(BRIDGE)" in text and "BRIDGE.exists()" not in text, path.name
