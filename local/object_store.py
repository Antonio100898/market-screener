"""Retained source files on this machine, compressed: the local stand-in for S3.

Same contract as ``screener.object_store.ImmutableObjectStore``: a file is stored
once under the SHA-256 of its original bytes, and every read returns exactly those
bytes or fails. On disk each file is gzip-compressed (SEC JSON and Inline-XBRL
shrink about 15x), and a read decompresses it in memory; nothing is unpacked to
disk.

Layout: ``local/data/raw/sha256/<first two hex digits>/<digest>.gz``.
"""
from __future__ import annotations

import gzip
import hashlib
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DATA_ROOT = Path(__file__).resolve().parent / "data"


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


class LocalObjectStore:
    def __init__(self, root: Path = DATA_ROOT):
        self.root = Path(root)

    def put_verified(self, data: bytes, media_type: str) -> VerifiedObject:
        """Store ``data`` once; an existing copy is verified, never rewritten.

        ``media_type`` is accepted for the S3 contract; a local file needs none.
        """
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
