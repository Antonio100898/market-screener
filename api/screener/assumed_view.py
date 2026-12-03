"""The company detail view with absent figures assumed zero, built at publication from retained evidence.

It is the view the FastAPI company route builds on request, made ahead of time so the PostgreSQL
detail endpoint serves it without reading any source. Strict stored figures never change.
"""
from __future__ import annotations

import json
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


def assumed_row(conn, base: Mapping, *, client, captured_fx: bool = True) -> dict | None:
    """One exported strict row's detail view with absent figures assumed zero, or None when not derivable.

    ``client`` locates the retained filings; a client with only ``cache_dir`` never reaches a source.
    With ``captured_fx`` the current rate is the one the strict row captured, else the latest stored rate."""
    from .api import _STRICT_KEYS, _assumed_fields, _fill_assumed_ratio_gaps
    try:
        bundle = evidence.EvidenceLoader(conn, client).load(base["cik"], base.get("ticker"))
        status, derived = sync._derive_evidence(bundle, assume_absent_zero=True)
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
    filled = _fill_assumed_ratio_gaps(row)
    assumed = _assumed_fields(row)
    shipped = sync.ship_row(row)
    shipped["assumed_zero"] = {"fields": assumed, "ratios": filled}
    return shipped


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
    shipped = assumed_row(conn, base, client=SimpleNamespace(cache_dir=cache_dir))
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
