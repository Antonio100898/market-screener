"""Source files from SEC, EDINET and JPX: stored once by checksum, found through an index.

The one place the engine stores and finds a downloaded file. Each file is kept
exactly as downloaded in an object store; the index records where it came from
(URL), which company and filing it belongs to, and its checksum. A file that
changes at its source (a filing list, Company Facts) is kept again as a new
version; ``latest`` returns the newest.

On this machine: ``LocalObjectStore`` plus a SQLite index, both under
``SCREENER_SOURCE_ROOT`` (default ``local/data`` in the repo).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import astuple, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .object_store import LocalObjectStore

DEFAULT_ROOT = Path(__file__).resolve().parents[3] / "local" / "data"
_COLUMNS = "url, sha256, size, kind, company, accession, form, filed, fetched_at, metadata"


@dataclass(frozen=True)
class SourceFile:
    url: str
    sha256: str
    size: int
    kind: str
    company: str | None
    accession: str | None
    form: str | None
    filed: str | None
    fetched_at: str
    metadata: str | None = None  # JSON: the source's own record of the file, e.g. EDINET's list row


class SqliteSourceIndex:
    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # several processes share the index: wait for each other's writes;
        # threads of one process share this connection under the lock
        self.conn = sqlite3.connect(path, timeout=300, check_same_thread=False)
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS source_file (
            url TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
            kind TEXT NOT NULL, company TEXT, accession TEXT, form TEXT, filed TEXT,
            fetched_at TEXT NOT NULL, PRIMARY KEY (url, sha256))""")
        if "metadata" not in {row[1] for row in self.conn.execute("PRAGMA table_info(source_file)")}:
            self.conn.execute("ALTER TABLE source_file ADD COLUMN metadata TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS source_file_company ON source_file (kind, company)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS source_file_accession ON source_file (kind, accession)")

    def add(self, file: SourceFile) -> None:
        with self.lock:
            # the same bytes seen again become the newest version again, with
            # the details given this time
            self.conn.execute(f"INSERT INTO source_file ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                              " ON CONFLICT (url, sha256) DO UPDATE SET fetched_at = excluded.fetched_at,"
                              " kind = excluded.kind,"
                              " company = coalesce(excluded.company, company),"
                              " accession = coalesce(excluded.accession, accession),"
                              " form = coalesce(excluded.form, form),"
                              " filed = coalesce(excluded.filed, filed),"
                              " metadata = coalesce(excluded.metadata, metadata)",
                              astuple(file))
            self.conn.commit()

    def select(self, where: str, *values) -> list[SourceFile]:
        with self.lock:
            rows = self.conn.execute(
                f"SELECT {_COLUMNS} FROM source_file WHERE {where}"
                " ORDER BY filed DESC, fetched_at DESC", values).fetchall()
        return [SourceFile(*row) for row in rows]

    def distinct_companies(self, kind: str) -> list[str]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT DISTINCT company FROM source_file WHERE kind = ? AND company IS NOT NULL"
                " ORDER BY company", (kind,)).fetchall()
        return [row[0] for row in rows]


class SourceFiles:
    def __init__(self, objects, index):
        self.objects, self.index = objects, index

    def put(self, data: bytes, *, url: str, kind: str, company: str | None = None,
            accession: str | None = None, form: str | None = None,
            filed: str | None = None, metadata: dict | None = None) -> SourceFile:
        stored = self.objects.put_verified(data, "")
        file = SourceFile(url, stored.content_sha256, stored.byte_size, kind, company,
                          accession, form, filed, datetime.now(timezone.utc).isoformat(),
                          json.dumps(metadata, sort_keys=True) if metadata is not None else None)
        self.index.add(file)
        return file

    def read(self, file: SourceFile) -> bytes:
        return self.objects.read_verified(f"raw/sha256/{file.sha256}", file.sha256, file.size)

    def has(self, url: str) -> bool:
        return bool(self.index.select("url = ?", url))

    def latest(self, kind: str, company: str) -> SourceFile | None:
        """The company's newest file of this kind: latest filing, then latest download."""
        found = self.index.select("kind = ? AND company = ?", kind, company)
        return found[0] if found else None

    def filing(self, kind: str, accession: str) -> SourceFile | None:
        """The newest file of this kind stored for one filing (SEC accession, EDINET docID)."""
        found = self.index.select("kind = ? AND accession = ?", kind, accession)
        return found[0] if found else None

    def companies(self, kind: str) -> list[str]:
        """Every company with at least one stored file of this kind, sorted."""
        return self.index.distinct_companies(kind)

    def fingerprints(self, kinds: tuple[str, ...], company: str | None = None) -> dict[str, tuple]:
        """Per company, the checksum of the newest version of each stored file of
        these kinds: it changes exactly when what the engine reads changes."""
        marks = ",".join("?" * len(kinds))
        where = f"kind IN ({marks})" + (" AND company = ?" if company is not None else "")
        values = (*kinds, company) if company is not None else kinds
        newest: dict[tuple, str] = {}
        for file in self.index.select(where, *values):  # newest first
            newest.setdefault((file.company, file.kind, file.url), file.sha256)
        found: dict[str, list] = {}
        for (owner, kind, url), sha256 in newest.items():
            found.setdefault(owner, []).append((kind, url, sha256))
        return {owner: tuple(sorted(entries)) for owner, entries in found.items()}

    def all(self, kind: str, company: str | None = None) -> list[SourceFile]:
        if company is None:
            return self.index.select("kind = ?", kind)
        return self.index.select("kind = ? AND company = ?", kind, company)


def open_local(root: str | Path | None = None) -> SourceFiles:
    root = Path(root or os.getenv("SCREENER_SOURCE_ROOT") or DEFAULT_ROOT)
    return SourceFiles(LocalObjectStore(root), SqliteSourceIndex(root / "index.db"))
