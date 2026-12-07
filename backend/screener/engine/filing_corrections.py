"""Per-company filing corrections, loaded from ``data/filing_corrections.json``.

Each table names one kind of correction. ``about`` says why the kind exists and
what evidence admits an entry; an entry's ``note`` says what was read in that
company's filing. JSON has no tuples, sets, decimals or dates, so values carry
them explicitly: arrays are tuples, ``{"set": [...]}`` a frozenset,
``{"decimal": "0.001"}`` a Decimal, ``{"date": "2025-12-31"}`` a date and
``{"map": [[key, value], ...]}`` a dict.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

PATH = Path(__file__).parents[1] / "data" / "filing_corrections.json"


def decode(value):
    if isinstance(value, list):
        return tuple(decode(item) for item in value)
    if isinstance(value, dict):
        (kind, inner), = value.items()
        if kind == "set":
            return frozenset(decode(item) for item in inner)
        if kind == "decimal":
            return Decimal(inner)
        if kind == "date":
            return date.fromisoformat(inner)
        if kind == "map":
            return {decode(key): decode(item) for key, item in inner}
        raise ValueError(f"unknown value kind {kind!r}")
    return value


def encode(value):
    if isinstance(value, tuple):
        return [encode(item) for item in value]
    if isinstance(value, frozenset):
        return {"set": sorted((encode(item) for item in value), key=json.dumps)}
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    if isinstance(value, dict):
        return {"map": [[encode(key), encode(item)] for key, item in value.items()]}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"cannot store {type(value).__name__}")


def load(path: Path = PATH) -> dict[str, dict | frozenset]:
    """Every table as the lookup its code reads: a dict, or a frozenset of keys."""
    tables = json.loads(path.read_text(encoding="utf-8"))
    out = {}
    for name, table in tables.items():
        if not table.get("about"):
            raise ValueError(f"{name}: a correction table must say why it exists")
        entries = table["entries"]
        if table["shape"] == "set":
            keys = [decode(entry["key"]) for entry in entries]
            lookup = frozenset(keys)
        elif table["shape"] == "map":
            keys = [decode(entry["key"]) for entry in entries]
            lookup = {key: decode(entry["value"]) for key, entry in zip(keys, entries)}
        else:
            raise ValueError(f"{name}: unknown shape {table['shape']!r}")
        if len(lookup) != len(entries):
            raise ValueError(f"{name}: duplicate entry")
        out[name] = lookup
    return out
