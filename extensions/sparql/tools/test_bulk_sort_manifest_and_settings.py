"""Tools without GreyCat: the partial sort modes only read back the manifest's files; a public address written as a
single number and an unreadable slowness threshold are refused. No real data."""
import gzip
import io
import json
import socket
from pathlib import Path

import pytest

import common
import benchmark
import endpoint_probe
import bulk_sort

A = b"""<e:Nantes> <e:label> "Nantes"@fr .
<e:Nantes> <e:country> <e:France> .
<e:Paris> <e:label> "Paris"@fr .
<e:Paris> <e:country> <e:France> .
"""
# the same counts, one value corrected
B = A.replace(b'"Paris"@fr', b'"Paname"@fr').replace(b"<e:Nantes>", b"<e:Nantez>")


def sort(tmp_path, name, nt):
    out, work = tmp_path / name, tmp_path / f"{name}_work"
    out.mkdir()
    work.mkdir()
    manifest = bulk_sort.sort_all(bulk_sort.triples(io.BytesIO(nt)), out, work, log=lambda _: None)
    return out, manifest


class FakeS3:
    """An in-memory Cellar: get_object, download_file, upload_file."""

    def __init__(self, files):
        self.files = dict(files)

    def _read(self, key):
        if key not in self.files:
            # as with botocore: a missing object is an error with the code NoSuchKey (common.missing_in_cellar)
            error = KeyError(key)
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        return self.files[key]

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._read(Key))}

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self._read(key))

    def upload_file(self, path, bucket, key):
        self.files[key] = Path(path).read_bytes()


@pytest.mark.parametrize("mode", ["SORT_WORDS_ONLY", "SORT_INDEXES_ONLY", "SORT_DICTIONARY_ONLY", "SORT_OBJECTS_ONLY"])
def test_a_partial_sort_only_reads_files_that_are_the_manifests(tmp_path, monkeypatch, mode):
    """The partial sort modes (SORT_WORDS_ONLY, SORT_INDEXES_ONLY, SORT_DICTIONARY_ONLY) rebuild a file from values.gz or
    terms.gz as they are in the Cellar. Without comparing them with the manifest's fingerprints, the new file would
    receive its fingerprint and the manifest would be uploaded again: the loader only checks the file it loads
    (words.gz, keys.gz), which would pass. A values.gz that is not the manifest's (sort run again in the same place,
    cut short) would give an index built from other values than the graph's."""
    a, ma = sort(tmp_path, "a", A)
    b, _ = sort(tmp_path, "b", B)
    bulk_sort.words_into(ma, a / "values.gz", a / "words.gz", tmp_path / "a_work")
    files = {f"sort/{p.name}": p.read_bytes() for p in a.iterdir()}
    files["sort/manifest.json"] = json.dumps(ma).encode()
    for name in ("terms.gz", "values.gz"):
        files[f"sort/{name}"] = (b / name).read_bytes()   # those of another sort, not described by the manifest
    s3 = FakeS3(files)
    monkeypatch.setattr(common, "s3_client", lambda: s3)
    monkeypatch.setenv("SORTED_SET_PREFIX", "sort")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "w"))
    monkeypatch.setenv(mode, "1")
    try:
        bulk_sort.main()
    except bulk_sort.SortError as e:
        print("refused:", e)
        return
    written = json.loads(s3.files["sort/manifest.json"])
    print(mode, ": manifest uploaded again, fingerprints", written["hashes"])
    pytest.fail(f"{mode} rebuilt a file from files that are not the manifest's, without any warning")


def test_a_public_address_written_as_one_number_is_refused():
    """benchmark.is_public: a host without a dot is taken for a service on the same network. An IPv4 address written
    as a single number (decimal or hexadecimal) has no dot, and the system reads it as a public address."""
    url = "http://184549377:8080/sparql"     # 11.0.0.1, the first public address after 10/8, written as one number
    resolved = socket.getaddrinfo("184549377", 8080, proto=socket.IPPROTO_TCP)[0][4][0]
    print("address seen by the system:", resolved, "; public for the guard:", benchmark.is_public(url))
    assert not resolved.startswith(("10.", "127.", "192.168.", "172."))
    assert benchmark.is_public(url)
    assert benchmark.is_public("http://0x0b000001/sparql")


def test_a_slowness_threshold_that_is_not_a_number_is_refused():
    """PROBE_SLOW_SECONDS=nan (or inf): no duration is greater, so the probe would never report "slow"."""
    for value in ("nan", "inf"):
        try:
            settings = endpoint_probe.settings_from({"PROBE_URL": "http://bridge", "PROBE_SLOW_SECONDS": value})
        except (SystemExit, ValueError):
            continue
        ticks = iter([0.0, 9.0] * 4)
        results = endpoint_probe.probe(settings, get=lambda url, **_: (200, b'{"boolean": true}'), clock=lambda: next(ticks))
        print(value, ":", endpoint_probe.verdict(results), [r["seconds"] for r in results])
        assert endpoint_probe.verdict(results) != "ok", f"PROBE_SLOW_SECONDS={value}: 9 s per check, reported ok"
