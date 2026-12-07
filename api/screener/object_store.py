from __future__ import annotations

import gzip
import hashlib
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from .storage_config import StorageSettings


class ObjectVerificationError(RuntimeError):
    pass


@dataclass(frozen=True)
class VerifiedObject:
    content_sha256: str
    object_key: str
    byte_size: int
    verified_at: datetime


def content_address(data: bytes) -> tuple[str, str]:
    digest = hashlib.sha256(data).hexdigest()
    return digest, f"raw/sha256/{digest}"


def create_s3_client(settings: StorageSettings | None = None) -> Any:
    current = settings or StorageSettings.from_env()
    return boto3.client(
        "s3",
        endpoint_url=current.s3_endpoint_url,
        aws_access_key_id=current.s3_access_key_id,
        aws_secret_access_key=current.s3_secret_access_key,
        region_name=current.s3_region,
        config=Config(s3={"addressing_style": "path"}),
    )


class ImmutableObjectStore:
    def __init__(self, client: Any, bucket: str):
        self.client = client
        self.bucket = bucket

    def put_verified(self, data: bytes, media_type: str) -> VerifiedObject:
        digest, key = content_address(data)
        try:
            self._read_verified(key, digest, len(data))
        except ClientError as exc:
            if not _is_missing(exc):
                raise
            try:
                self.client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=data,
                    ContentType=media_type,
                    Metadata={"sha256": digest},
                    IfNoneMatch="*",
                )
            except ClientError as upload_error:
                if not _is_precondition_failed(upload_error):
                    raise
        else:
            return VerifiedObject(digest, key, len(data), datetime.now(timezone.utc))

        self._read_verified(key, digest, len(data))
        return VerifiedObject(digest, key, len(data), datetime.now(timezone.utc))

    def read_verified(
        self, key: str, expected_sha256: str, expected_size: int
    ) -> bytes:
        return self._read_verified(key, expected_sha256, expected_size)

    def _read_verified(self, key: str, expected_sha256: str, expected_size: int) -> bytes:
        if type(expected_size) is not int or expected_size < 0:
            raise ObjectVerificationError("Expected object byte size must be a nonnegative integer")
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            data = body.read(expected_size + 1)
            if len(data) == expected_size:
                # The EOF read retains StreamingBody's Content-Length validation.
                data += body.read(1)
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()
        if len(data) != expected_size:
            raise ObjectVerificationError(
                f"Object {key} has {len(data)} bytes; expected {expected_size}"
            )
        actual_sha256 = hashlib.sha256(data).hexdigest()
        if actual_sha256 != expected_sha256:
            raise ObjectVerificationError(
                f"Object {key} hash does not match its content address"
            )
        return data


class LocalObjectStore:
    """The same contract on this machine's disk, each file gzip-compressed.

    Layout: ``<root>/raw/sha256/<first two hex digits>/<digest>.gz``. A read
    decompresses in memory; nothing is unpacked to disk.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put_verified(self, data: bytes, media_type: str) -> VerifiedObject:
        """Store ``data`` once; an existing copy is verified, never rewritten."""
        digest, key = content_address(data)
        path = self._path(key)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            # write beside the target, then rename: a crash never leaves a partial file
            handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".partial")
            try:
                with os.fdopen(handle, "wb") as out:
                    out.write(gzip.compress(data, compresslevel=6, mtime=0))
                os.replace(temporary, path)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
        self.read_verified(key, digest, len(data))
        return VerifiedObject(digest, key, len(data), datetime.now(timezone.utc))

    def read_verified(self, key: str, expected_sha256: str, expected_size: int) -> bytes:
        if type(expected_size) is not int or expected_size < 0:
            raise ObjectVerificationError("Expected object byte size must be a nonnegative integer")
        try:
            with gzip.open(self._path(key), "rb") as compressed:
                data = compressed.read(expected_size + 1)
        except (OSError, EOFError) as exc:
            raise ObjectVerificationError(f"Object {key} is missing or unreadable") from exc
        if len(data) != expected_size:
            raise ObjectVerificationError(
                f"Object {key} has {len(data)} bytes; expected {expected_size}"
            )
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ObjectVerificationError(f"Object {key} hash does not match its content address")
        return data

    def _path(self, key: str) -> Path:
        prefix, _, digest = key.rpartition("/")
        if prefix != "raw/sha256" or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ObjectVerificationError(f"Object key {key!r} is not a content address")
        return self.root / prefix / digest[:2] / f"{digest}.gz"


def _is_missing(exc: ClientError) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return code in {"404", "NoSuchKey", "NotFound"}


def _is_precondition_failed(exc: ClientError) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return code in {"412", "PreconditionFailed"}
