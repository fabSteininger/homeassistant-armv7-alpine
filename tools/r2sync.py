#!/usr/bin/env python3
"""Our wheel index on R2: publish a local wheels directory to a bucket, or seed one from it.

Usage:
  r2sync.py publish KEYS_FILE WHEELS_DIR BUCKET [--replace]
      WHEELS_DIR/musllinux/*.whl to the bucket as a PEP 503 index.
  r2sync.py seed KEYS_FILE WHEELS_DIR BUCKET
      The bucket's wheels missing from WHEELS_DIR/musllinux into it (verified against the
      bucket's MD5 where it has one), to start or continue a build elsewhere.

BUCKET: public (the index devices use) or staging (for moving build state between machines).
KEYS_FILE holds `key: value` lines (account_id, endpoint, bucket, staging_bucket,
access_key_id, secret_access_key), as written by r2_setup.py; one token covers both buckets.

Publishing is safe with several publishers at once, like the scopeful package store:
- Wheels are immutable: uploaded with If-None-Match: *. A wheel already in the bucket with
  other content is reported and kept, unless --replace (one publisher only), which overwrites it.
- Index pages (musllinux-index/<name>/, the key uv requests) are built from the bucket
  listing, not the local directory, so they list every publisher's wheels, and are written
  only after all wheels are up (uv fails hard on a listed wheel that 404s). Each page write
  is conditional on the page ETag seen before that listing; a writer that lost a race (412)
  lists again and rebuilds. Pages only gain wheels here, so writers converge.
Human directory listings (musllinux/ and musllinux-index/ themselves) are generated the
same way for browsing; pip never fetches those URLs, so they cannot affect installs.
Nothing is deleted.
"""

import hashlib
import logging
import os
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
from beartype import beartype
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

WHEELS = "musllinux/"
PAGES = "musllinux-index/"
WORKERS = 16
ROUNDS = 5
WHEEL_CACHE = "public, max-age=3600"
PAGE_CACHE = "public, max-age=300"


@beartype
def load_keys(path: Path) -> dict[str, str]:
    return dict(line.split(": ", 1) for line in path.read_text().splitlines() if ": " in line)


@beartype
def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


@beartype
def project(wheel: str) -> str:
    """PEP 503 normalized project name of a wheel file name."""
    return re.sub(r"[-_.]+", "-", wheel.split("-", 1)[0]).lower()


@beartype
def page(wheels: list[str]) -> bytes:
    return "".join(f'<a href="../../{WHEELS}{w}">{w}</a><br>\n' for w in sorted(wheels)).encode()


@beartype
def listing(title: str, links: list[tuple[str, str]]) -> bytes:
    """Human directory listing page; pip never fetches these URLs."""
    rows = "".join(f'<a href="{href}">{text}</a><br>\n' for href, text in sorted(links))
    return f"<title>{title}</title>\n<h1>{title}</h1>\n{rows}".encode()


@beartype
def precondition_failed(exc: ClientError) -> bool:
    return exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412


BUCKETS = {"public": "bucket", "staging": "staging_bucket"}


class Bucket:
    @beartype
    def __init__(self, keys: dict[str, str], which: str) -> None:
        assert which in BUCKETS, f"bucket must be one of {sorted(BUCKETS)}, got {which!r}"
        self.name = keys[BUCKETS[which]]
        self.s3 = boto3.client(
            "s3",
            endpoint_url=keys["endpoint"],
            aws_access_key_id=keys["access_key_id"],
            aws_secret_access_key=keys["secret_access_key"],
            region_name="auto",
            config=Config(signature_version="s3v4", max_pool_connections=WORKERS * 2,
                          retries={"max_attempts": 5, "mode": "standard"}),
        )

    @beartype
    def objects(self, prefix: str) -> dict[str, tuple[str, int]]:
        """Key -> (ETag, size) of every object under prefix. The ETag is the MD5 for single-part
        uploads (ours), "<md5>-<parts>" for multipart ones (e.g. by wrangler)."""
        return {
            obj["Key"]: (obj["ETag"].strip('"'), obj["Size"])
            for p in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.name, Prefix=prefix)
            for obj in p.get("Contents", [])
        }

    @beartype
    def etags(self, prefix: str) -> dict[str, str]:
        return {key: etag for key, (etag, _) in self.objects(prefix).items()}

    @beartype
    def put(self, key: str, body: bytes, content_type: str, cache: str, *, if_match: str | None) -> bool:
        """Conditional single-part PUT: if_match is the expected ETag, None = must not exist.
        False if the condition failed."""
        cond = {"IfMatch": f'"{if_match}"'} if if_match else {"IfNoneMatch": "*"}
        try:
            self.s3.put_object(Bucket=self.name, Key=key, Body=body, ContentType=content_type,
                               CacheControl=cache, **cond)
        except ClientError as exc:
            if precondition_failed(exc):
                return False
            raise
        return True


@beartype
def upload_wheels(bucket: Bucket, local: dict[str, Path], replace: bool) -> None:
    remote = bucket.objects(WHEELS)
    todo = []
    for name, path in local.items():
        etag, size = remote.get(WHEELS + name, (None, 0))
        if etag is None:
            todo.append((name, path, None))
        elif etag != md5(path.read_bytes()) and ("-" not in etag or size != path.stat().st_size):
            if replace:
                todo.append((name, path, etag))
            else:
                logger.warning("%s differs from the published one, kept (--replace overwrites)", name)
    logger.info("%d wheels, %d in the bucket, uploading %d", len(local), len(remote), len(todo))

    def one(job: tuple[str, Path, str | None]) -> None:
        name, path, etag = job
        if not bucket.put(WHEELS + name, path.read_bytes(), "application/octet-stream", WHEEL_CACHE, if_match=etag):
            logger.warning("%s changed in the bucket meanwhile (another publisher), kept", name)

    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(one, todo))


@beartype
def publish_pages(bucket: Bucket) -> None:
    for round_ in range(1, ROUNDS + 1):
        seen = bucket.etags(PAGES)  # before listing the wheels, see the module docstring
        wheel_etags = bucket.etags(WHEELS)
        projects: dict[str, list[str]] = {}
        for key in wheel_etags:
            if not key.endswith(".whl"):
                continue  # e.g. the musllinux/ listing page itself, not a wheel
            name = key.removeprefix(WHEELS)
            projects.setdefault(project(name), []).append(name)
        todo = []
        for proj, wheels in projects.items():
            key, body = f"{PAGES}{proj}/", page(wheels)
            if seen.get(key) != md5(body):
                todo.append((key, body, seen.get(key)))
        wheels_body = listing("musllinux/", [(name, name) for wheels in projects.values() for name in wheels])
        if wheel_etags.get(WHEELS) != md5(wheels_body):
            todo.append((WHEELS, wheels_body, wheel_etags.get(WHEELS)))
        index_body = listing("musllinux-index/", [(f"{proj}/", f"{proj}/") for proj in projects])
        if seen.get(PAGES) != md5(index_body):
            todo.append((PAGES, index_body, seen.get(PAGES)))

        with ThreadPoolExecutor(WORKERS) as pool:
            lost = [key for (key, *_), ok in zip(todo, pool.map(
                lambda job: bucket.put(job[0], job[1], "text/html", PAGE_CACHE, if_match=job[2]), todo), strict=True) if not ok]
        logger.info("round %d: %d projects, %d pages+listings written, %d lost to another publisher",
                    round_, len(projects), len(todo) - len(lost), len(lost))
        if not lost:
            return
    sys.exit(f"index pages still contended after {ROUNDS} rounds")


@beartype
def seed(bucket: Bucket, wheels: Path) -> None:
    """Download the bucket's wheels that wheels/ lacks; a local file of the same name is kept
    (reported if it differs)."""
    wheels.mkdir(parents=True, exist_ok=True)
    remote = bucket.objects(WHEELS)
    todo = []
    for key, (etag, size) in remote.items():
        if not key.endswith(".whl"):
            continue  # e.g. the musllinux/ listing page, not a wheel
        path = wheels / key.removeprefix(WHEELS)
        if not path.exists():
            todo.append((key, etag, path))
        elif path.stat().st_size != size or ("-" not in etag and md5(path.read_bytes()) != etag):
            logger.warning("%s differs from the bucket's, kept", path.name)
    logger.info("%d wheels in the bucket, downloading %d", len(remote), len(todo))

    def one(job: tuple[str, str, Path]) -> None:
        key, etag, path = job
        body = bucket.s3.get_object(Bucket=bucket.name, Key=key)["Body"].read()
        assert "-" in etag or md5(body) == etag, f"{key}: MD5 mismatch"
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(one, todo))


@beartype
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("botocore").setLevel(logging.WARNING)
    args = [a for a in sys.argv[1:] if a != "--replace"]
    assert len(args) == 4 and args[0] in ("publish", "seed"), __doc__
    command, keys_file, wheels_dir, which = args[0], Path(args[1]), Path(args[2]), args[3]
    bucket = Bucket(load_keys(keys_file), which)
    if command == "seed":
        assert "--replace" not in sys.argv, "--replace is for publish"
        seed(bucket, wheels_dir / "musllinux")
        return
    local = {p.name: p for p in sorted((wheels_dir / "musllinux").glob("*.whl"))}
    upload_wheels(bucket, local, "--replace" in sys.argv)
    publish_pages(bucket)


if __name__ == "__main__":
    main()
