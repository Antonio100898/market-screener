"""Parsed retained EDINET archives, cached by content.

Mapping one retained annual archive costs 0.1–0.4 s of XML parsing and is redone
on every derive. The archive is the evidence and never changes, so its mapped
form is cached under a key of the archive's SHA-256, the filing record and
ticker, and a fingerprint of the code that maps it. A changed archive or changed
mapping code misses the cache; entries written by older code sit in another
folder and are deleted when the new folder is first created.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import pickle
import re
import shutil
import tempfile
from functools import cache
from pathlib import Path

# Every screener module the mapping imports, at module or function level.
# tests/test_parsed_cache.py fails when the mapping starts importing another.
PARSER_FILES = ("sources/edinet_mapper.py", "sources/edinet.py", "sources/inline_xbrl.py",
                "sources/statements.py", "engine/models.py")
# Engine functions the mapping calls; fingerprinted by source and the globals they read.
PARSER_FUNCTIONS = (("engine.normalize", "debt_evidence_roles"),)


def _value_text(value) -> str:
    if isinstance(value, re.Pattern):
        return f"{value.pattern}/{value.flags}"
    if isinstance(value, (set, frozenset)):
        return repr(sorted(value))
    return repr(value)


def _function_text(function, seen: set) -> str:
    if function in seen:
        return ""
    seen.add(function)
    parts = [inspect.getsource(function)]
    for name in function.__code__.co_names:
        value = function.__globals__.get(name)
        if inspect.isfunction(value) and value.__module__.startswith("screener."):
            parts.append(_function_text(value, seen))
        elif value is not None and not inspect.ismodule(value) and not callable(value):
            parts.append(f"{name}={_value_text(value)}")
    return "\n".join(parts)


@cache
def fingerprint() -> str:
    import importlib

    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for name in PARSER_FILES:
        digest.update((root / name).read_bytes())
    for module, function in PARSER_FUNCTIONS:
        target = getattr(importlib.import_module(f"screener.{module}"), function)
        digest.update(_function_text(target, set()).encode())
    return digest.hexdigest()[:16]


def load_or_build(root: Path, record: dict, archive: bytes, ticker: str | None, build) -> dict:
    """``build(record, archive, ticker=ticker)``, read from the cache when it has run before."""
    key = hashlib.sha256(archive)
    key.update(json.dumps([record, ticker], sort_keys=True, default=str).encode())
    folder = Path(root) / fingerprint()
    path = folder / f"{key.hexdigest()}.pickle"
    try:
        return pickle.loads(path.read_bytes())
    except (OSError, pickle.UnpicklingError, EOFError):
        pass
    mapped = build(record, archive, ticker=ticker)
    if not folder.exists():
        for old in Path(root).glob("*"):
            shutil.rmtree(old, ignore_errors=True)
    temporary = None
    try:  # a failed write only costs the next run a parse
        folder.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(handle, "wb") as out:
            out.write(pickle.dumps(mapped, protocol=pickle.HIGHEST_PROTOCOL))
        os.replace(temporary, path)
    except OSError:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
    return mapped
