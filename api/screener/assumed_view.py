"""The company detail view with absent figures assumed zero, built at publication from retained evidence.

It is the view the FastAPI company route builds on request, made ahead of time so the PostgreSQL
detail endpoint serves it without reading any source. Strict stored figures never change.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import pickle
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable, Mapping

from . import evidence, store, sync
from .display_publication import CAPTURE_FIELDS, canonical_bytes, capture_fields, digest
from .workers import ordered_map, worker_count

CHUNK = 25
DERIVATION_FAILED = "The retained evidence could not be derived with absent figures assumed zero; strict filing values are shown."
EVIDENCE_CHANGED = ("The local retained evidence no longer derives the released snapshot, so no assumed view was built "
                    "from it; strict filing values are shown.")
MARKET_DIFFERS = "The assumed view priced different market or metadata inputs than the strict row; strict filing values are shown."
NOTE = "Absent debt, goodwill and intangibles are assumed 0 where disclosed; P/E and P/TBV stay strict filing values."


_REUSED_DIR = "assumed-derived"
_EVIDENCE_FILES = ("companyfacts_{cik}.json", "dimensioned_{cik}.json", "filing_shares_{cik}.json",
                   "sec-inline/current/{cik}.json")


@functools.lru_cache(maxsize=1)
def _code_digest() -> str:
    """The engine's own source: a code change rebuilds every reused derivation."""
    package = Path(__file__).parent
    hasher = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        hasher.update(path.relative_to(package).as_posix().encode() + b"\0" + path.read_bytes())
    return hasher.hexdigest()


def _reuse_key(cache_dir: Path, base: Mapping, canonical_sha256: str, loader) -> str:
    """Everything the assumed derivation reads: the company's retained files (by name, size and
    modification time; Inline-XBRL and EDINET documents those files name are immutable by
    accession), its priced security, the strict snapshot it must agree with, and the engine."""
    ticker, receipt = loader.identity(base["cik"], base.get("ticker"))
    files = []
    for pattern in _EVIDENCE_FILES:
        path = cache_dir / pattern.format(cik=base["cik"])
        stat = path.stat() if path.exists() else None
        files.append((pattern, stat and (stat.st_size, stat.st_mtime_ns)))
    return hashlib.sha256(json.dumps([store.ENGINE_VERSION, _code_digest(), base["cik"], ticker, receipt,
                                      canonical_sha256, files], default=str).encode()).hexdigest()


def _derive_assumed(conn, base: Mapping, client, canonical_sha256: str | None):
    """(status, derived) with absent figures assumed zero; with ``canonical_sha256`` an unchanged
    company reuses its last derivation, since prices, not filings, change from day to day."""
    loader = evidence.EvidenceLoader(conn, client)
    if canonical_sha256 is None:
        return sync._derive_evidence(loader.load(base["cik"], base.get("ticker")), assume_absent_zero=True)
    cache_dir = Path(client.cache_dir)
    key = _reuse_key(cache_dir, base, canonical_sha256, loader)
    path = cache_dir / _REUSED_DIR / f"{base['cik']}.pickle"
    try:
        stored_key, result = pickle.loads(zlib.decompress(path.read_bytes()))
        if stored_key == key:
            return result
    except (OSError, ValueError, EOFError, pickle.UnpicklingError, zlib.error):
        pass
    result = sync._derive_evidence(loader.load(base["cik"], base.get("ticker")), assume_absent_zero=True)
    path.parent.mkdir(exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_bytes(zlib.compress(pickle.dumps((key, result), protocol=pickle.HIGHEST_PROTOCOL), 1))
    os.replace(temporary, path)
    return result


def assumed_row(conn, base: Mapping, *, client, captured_fx: bool = True,
                canonical_sha256: str | None = None) -> dict | None:
    """One exported strict row's detail view with absent figures assumed zero, or None when not derivable.

    ``client`` locates the retained filings; a client with only ``cache_dir`` never reaches a source.
    With ``captured_fx`` the current rate is the one the strict row captured, else the latest stored rate.
    ``canonical_sha256`` names the strict snapshot and lets an unchanged company reuse its derivation."""
    from .api import _STRICT_KEYS, _assumed_fields, _fill_assumed_ratio_gaps
    try:
        status, derived = _derive_assumed(conn, base, client, canonical_sha256)
    except Exception:
        return None
    if derived is None or status not in {"ok", "pending_facts"}:
        return None
    closes = store.price_history(conn, base["cik"])
    row = {**base, **derived}
    fx_records = {pair: store.fx_history(conn, *pair) for pair in sync._fx_pairs(row)}
    if captured_fx:
        fx_records = {pair: _captured_rate(base, record) for pair, record in fx_records.items()}
    sync._set_fx_records(row, fx_records)
    sync.apply_price(row, row.get("price"))
    sync._price_the_ratio_history(row, closes, fx_records.get((sync._quote_currency(row), sync._reporting_currency(row))))
    for key in _STRICT_KEYS:
        row[key] = base.get(key)
    # A fiscal year the company filed nothing for has nothing to assume: it shows "-",
    # never a row of assumed zeros (SPCX before its first annual report).
    reported = _reported_years(base)
    row["annual_ratios"] = {year: cell for year, cell in (row.get("annual_ratios") or {}).items()
                            if str(year) in reported}
    filled = _fill_assumed_ratio_gaps(row)
    assumed = _assumed_fields(row)
    shipped = sync.ship_row(row)
    shipped["assumed_zero"] = {"fields": assumed, "ratios": filled}
    return shipped


def _reported_years(base: Mapping) -> set[str]:
    """Fiscal years the strict row carries any filed yearly figure for."""
    return {str(year) for key, series in base.items()
            if (key == "annual_ratios" or key.startswith("annual_")) and isinstance(series, Mapping)
            for year in series}


def _captured_rate(base: Mapping, record: dict | None) -> dict | None:
    """The stored FX history priced at the rate the strict row captured at export.

    The current rate must be the one the strict row shows; the stored series still prices
    the ratio history, as the export did. Without a captured rate the pair stays unavailable."""
    if record is None:
        return None
    for field in ("fx", "valuation_fx"):
        captured = base.get(field) or {}
        if (captured.get("base"), captured.get("counter")) == (record["base"], record["counter"]):
            return {**record, **{key: captured[key] for key in ("rate", "asof", "source")}}
    return None


def _view(conn, cache_dir: Path, canonical_sha256: str, base: Mapping) -> tuple[dict | None, str | None]:
    # The released snapshot must be the one these local files derive; otherwise the two views would differ.
    stored = conn.execute("SELECT data FROM snapshot WHERE cik = ?", (base["cik"],)).fetchone()
    if stored is None or stored["data"] is None or digest(json.loads(stored["data"])) != canonical_sha256:
        return None, EVIDENCE_CHANGED
    shipped = assumed_row(conn, base, client=SimpleNamespace(cache_dir=cache_dir), canonical_sha256=canonical_sha256)
    if shipped is None:
        return None, DERIVATION_FAILED
    if any(capture_fields(role, shipped) != capture_fields(role, base) for role in CAPTURE_FIELDS if role != "history"):
        return None, MARKET_DIFFERS
    shipped["assumption_mode"] = {"requested": True, "status": "APPLIED", "applied": list(shipped["assumed_zero"]["fields"]),
                                  "details": [], "note": NOTE, "basis_sha256": digest(base)}
    return shipped, None


def _assume_chunk(items, sqlite_path):
    from .company_import import _read_only_sqlite
    path = Path(sqlite_path)
    conn = _read_only_sqlite(path)
    try:
        result = []
        for security_id, canonical_sha256, base in items:
            row, reason = _view(conn, path.parent, canonical_sha256, base)
            result.append((security_id, None if row is None else canonical_bytes(row), reason))
        return result
    finally:
        conn.close()


def build(items: Iterable[tuple[int, str, Mapping]], sqlite_path: Path, *, reusable: Mapping[int, str] = {},
          load=lambda security_ids: {}, workers: int | None = None,
          progress=lambda message: None) -> dict[int, tuple[bytes | None, str | None]]:
    """(assumed row as canonical JSON bytes, unavailable reason) per security, from
    (security, canonical payload sha256, strict row).

    ``reusable`` names the exported-row basis of each parent view; a view built from the same row
    of the same snapshot is reused, its bytes read by ``load(security_ids)``. Views stay bytes so a
    whole cohort never sits parsed in memory."""
    items, reuse, work = list(items), [], []
    for security_id, canonical_sha256, base in items:
        if reusable.get(security_id) == digest(base):
            reuse.append(security_id)
        else:
            work.append((security_id, canonical_sha256, base))
    result = {security_id: (raw, None) for security_id, raw in load(reuse).items()}
    work.extend(item for item in items if item[0] in set(reuse) - set(result))  # a parent view that could not be read
    progress(f"assumed views: {len(result)} reused, {len(work)} to derive")
    chunks = [work[start:start + CHUNK] for start in range(0, len(work), CHUNK)]
    for index, chunk in enumerate(ordered_map(_assume_chunk, chunks, worker_count(workers), str(sqlite_path)), 1):
        result.update((security_id, (raw, reason)) for security_id, raw, reason in chunk)
        if index % 40 == 0:
            progress(f"assumed views derived {min(index * CHUNK, len(work))}/{len(work)}")
    return result
