import pytest

from cellar_upload import key_for, upload


class FakeS3:
    def __init__(self, buckets=(), corrupt=False):
        self.buckets = {b: {} for b in buckets}
        self.corrupt = corrupt

    def list_buckets(self):
        return {"Buckets": [{"Name": b} for b in self.buckets]}

    def create_bucket(self, Bucket):
        self.buckets[Bucket] = {}

    def upload_file(self, path, bucket, key, Config=None):
        data = open(path, "rb").read()
        self.buckets[bucket][key] = data[:-1] if self.corrupt else data

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.buckets[Bucket][Key])}


def test_the_credentials_call_is_bounded(monkeypatch):
    """`clever addon env` asks the API: an API that stops answering fails the call, it does not hold the upload."""
    import subprocess

    import cellar_upload

    seen = {}

    def run(command, **options):
        seen.update(options)
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(cellar_upload.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        cellar_upload.cellar_env("addon_test")
    assert seen["timeout"] == 120 and seen["check"] is True


def test_key_for():
    assert key_for("/example/en/", "/a/b/labels.ttl.gz") == "example/en/labels.ttl.gz"


def test_upload_creates_bucket_once_and_checks_size(tmp_path):
    f = tmp_path / "x.nt"
    f.write_bytes(b"abc")
    s3 = FakeS3()
    upload(s3, "b", "example", [str(f)], log=lambda *_: None)
    upload(s3, "b", "example", [str(f)], log=lambda *_: None)
    assert s3.buckets == {"b": {"example/x.nt": b"abc"}}


def test_upload_detects_size_mismatch(tmp_path):
    f = tmp_path / "x.nt"
    f.write_bytes(b"abc")
    with pytest.raises(RuntimeError):
        upload(FakeS3(corrupt=True), "b", "p", [str(f)], log=lambda *_: None)


class FakeResponse:
    def __init__(self, data, length=None):
        import io
        self.body = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data) if length is None else length)}

    def read(self, *a):
        return self.body.read(*a)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _upload_fileobj(self, f, bucket, key, Config=None):
    self.buckets[bucket][key] = f.read()


FakeS3.upload_fileobj = _upload_fileobj


def test_upload_streams_url_without_local_file():
    s3 = FakeS3()
    upload(s3, "b", "example/en", ["http://h/dumps/labels.ttl.gz"], log=lambda *_: None,
           opener=lambda url, timeout: FakeResponse(b"hello"))
    assert s3.buckets["b"] == {"example/en/labels.ttl.gz": b"hello"}


def test_url_truncated_transfer_is_detected():
    with pytest.raises(RuntimeError):
        upload(FakeS3(), "b", "p", ["http://h/x.bz2"], log=lambda *_: None,
               opener=lambda url, timeout: FakeResponse(b"hel", length=5))


def test_parse_env_strips_quotes():
    from cellar_upload import parse_env
    env = parse_env('CELLAR_ADDON_HOST="cellar.example"\nCELLAR_ADDON_KEY_ID="ABC"\n')
    assert env == {"CELLAR_ADDON_HOST": "cellar.example", "CELLAR_ADDON_KEY_ID": "ABC"}


def test_client_disables_automatic_checksums():
    from cellar_upload import client
    s3 = client({"CELLAR_ADDON_HOST": "cellar.example", "CELLAR_ADDON_KEY_ID": "a", "CELLAR_ADDON_KEY_SECRET": "b"})
    assert s3.meta.config.request_checksum_calculation == "when_required"
    assert s3.meta.endpoint_url == "https://cellar.example"


def test_the_cellar_client_retries_by_itself():
    """The Cellar sometimes answers 503 for a short moment: the client retries, 10 attempts at most, in adaptive mode."""
    from cellar_upload import client
    retries = client({"CELLAR_ADDON_HOST": "x", "CELLAR_ADDON_KEY_ID": "x", "CELLAR_ADDON_KEY_SECRET": "x"}).meta.config.retries
    assert retries["mode"] == "adaptive" and retries["total_max_attempts"] == 11
