"""Uploads files to a Cellar bucket. Specific to Clever Cloud: Cellar is its object storage, and the credentials come
from `clever addon env` (Clever Tools, logged in), never from the disk. Another object storage needs another script.

Usage: cellar_upload.py ADDON_ID BUCKET PREFIX FILE_OR_URL...
An http(s) URL is copied as a stream, without going through the local disk.
"""
import os
import subprocess
import sys
import urllib.request

import boto3
from botocore.config import Config
from boto3.s3.transfer import TransferConfig


def cellar_env(addon_id):
    # bounded: an API that stops answering fails here, with TimeoutExpired, instead of holding the upload
    out = subprocess.run(["clever", "addon", "env", addon_id], capture_output=True, text=True, check=True,
                         timeout=120).stdout
    return parse_env(out)


def parse_env(out):
    """Reads the output of `clever addon env`, whose values are in quotes."""
    env = {}
    for line in out.splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            env[name.strip()] = value.strip().strip('"')
    return env


def client(env):
    return boto3.client("s3", endpoint_url=f"https://{env['CELLAR_ADDON_HOST']}",
                        aws_access_key_id=env["CELLAR_ADDON_KEY_ID"],
                        aws_secret_access_key=env["CELLAR_ADDON_KEY_SECRET"],
                        # Cellar refuses the automatic checksums of recent boto3 versions. It sometimes answers
                        # "503 Service Unavailable" for a short moment: boto3 retries by itself, 10 attempts at most,
                        # in adaptive mode (as in extensions/sparql/tools/common.py).
                        config=Config(request_checksum_calculation="when_required",
                                      response_checksum_validation="when_required",
                                      retries={"max_attempts": 10, "mode": "adaptive"}))


def key_for(prefix, path):
    return f"{prefix.strip('/')}/{os.path.basename(path)}"


def upload(s3, bucket, prefix, paths, log=print, opener=urllib.request.urlopen):
    existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    if bucket not in existing:
        s3.create_bucket(Bucket=bucket)
    config = TransferConfig(multipart_chunksize=64 * 1024 * 1024, max_concurrency=4)
    for path in paths:
        key = key_for(prefix, path)
        if path.startswith(("http://", "https://")):
            with opener(path, timeout=300) as resp:
                expected = int(resp.headers["Content-Length"])
                s3.upload_fileobj(resp, bucket, key, Config=config)
        else:
            expected = os.path.getsize(path)
            s3.upload_file(path, bucket, key, Config=config)
        size = s3.head_object(Bucket=bucket, Key=key)["ContentLength"]
        if size != expected:
            raise RuntimeError(f"size mismatch for {key}: {size} != {expected}")
        log(f"{key}\t{size}")


if __name__ == "__main__":
    addon, bucket, prefix, *files = sys.argv[1:]
    upload(client(cellar_env(addon)), bucket, prefix, files)
