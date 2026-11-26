"""Share counts by class, read from a periodic filing's own XBRL instance.

Company Facts drops dimensioned facts, and SEC's quarterly datasets, which keep
them, appear about a month after each quarter closes. Until then a filer that
states its count only by share class has no count at all. This reads those
counts from the newest 10-Q/10-K/20-F/40-F itself at ingest, retains the
instance and what it says, and lets derive read them offline.

Layer 1: fetch, parse, retain. Which counts make a share total is decided in
`normalize`.
"""
from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

PERIODIC_FORMS = frozenset(("10-Q", "10-K", "20-F", "40-F"))
_TAGS = {("us-gaap", "CommonStockSharesOutstanding"),
         ("dei", "EntityCommonStockSharesOutstanding")}
_XBRLI = "{http://www.xbrl.org/2003/instance}"
_XBRLDI = "{http://xbrl.org/2006/xbrldi}"
_DIRECTORY = "filing-shares"


def retained_path(cache_dir: str | Path, cik: str) -> Path:
    return Path(cache_dir) / f"filing_shares_{cik}.json"


def instance_path(cache_dir: str | Path, cik: str, accession: str, document: str) -> Path:
    return Path(cache_dir) / _DIRECTORY / cik / accession.replace("-", "") / document


def _namespace(uri: str) -> str | None:
    if "fasb.org/us-gaap/" in uri:
        return "us-gaap"
    if "xbrl.sec.gov/dei/" in uri:
        return "dei"
    return None


def _local(qname: str, suffix: str) -> str:
    name = qname.rsplit(":", 1)[-1].strip()
    return name[:-len(suffix)] if name.endswith(suffix) else name


def parse_instance(payload: bytes, *, accession: str, form: str, filed: str) -> list[dict]:
    """Instant share counts reported under a dimension, as dimensioned-sidecar
    entries: segments spelled the way SEC's datasets spell them
    ("StatementClassOfStock=CommonClassA;"), each with its namespace."""
    root = ET.fromstring(payload)
    contexts: dict[str, tuple[str, str]] = {}
    for context in root.iter(f"{_XBRLI}context"):
        instant = context.find(f"{_XBRLI}period/{_XBRLI}instant")
        members = sorted(
            (_local(m.get("dimension", ""), "Axis"), _local(m.text or "", "Member"))
            for m in context.iter(f"{_XBRLDI}explicitMember"))
        if instant is None or not members or context.find(f".//{_XBRLDI}typedMember") is not None:
            continue
        contexts[context.get("id", "")] = (
            (instant.text or "").strip()[:10], "".join(f"{a}={m};" for a, m in members))
    units = {unit.get("id", ""): " ".join((m.text or "").strip() for m in unit.iter(f"{_XBRLI}measure"))
             for unit in root.iter(f"{_XBRLI}unit")}
    out, seen = [], set()
    for element in root:
        if not element.tag.startswith("{"):
            continue
        uri, _, tag = element.tag[1:].partition("}")
        ns = _namespace(uri)
        context = contexts.get(element.get("contextRef", ""))
        if ((ns, tag) not in _TAGS or context is None
                or not units.get(element.get("unitRef", ""), "").endswith("shares")
                or element.get(f"{{http://www.w3.org/2001/XMLSchema-instance}}nil") == "true"):
            continue
        try:
            value = float((element.text or "").strip())
        except ValueError:
            continue
        end, segments = context
        key = (ns, tag, end, segments)
        if key in seen:
            continue
        seen.add(key)
        out.append({"ns": ns, "tag": tag, "end": end, "val": value, "accn": accession,
                    "form": form, "filed": filed, "segments": segments})
    return out


def load(cache_dir: str | Path, cik: str) -> list[dict]:
    """Every retained filing record whose instance still matches its hash."""
    path = retained_path(cache_dir, cik)
    if not path.exists():
        return []
    try:
        records = json.loads(path.read_text()).get("filings") or []
    except ValueError:
        return []
    kept = []
    for record in records:
        raw = instance_path(cache_dir, cik, record["accession"], record["document"])
        if raw.exists() and hashlib.sha256(raw.read_bytes()).hexdigest() == record.get("sha256"):
            kept.append(record)
    return kept


# The namespace derive reads filing class counts under. They are kept apart from
# the dataset's own facts so they can only ever fill a share total: added to the
# dataset's namespaces, Berkshire's new class members made its registered class
# ambiguous and withheld every year of its EPS.
NAMESPACE = "filing-shares"


def with_filing_shares(dimensioned: dict | None, cache_dir: str | Path, cik: str, *,
                       namespace: str | None = NAMESPACE) -> dict | None:
    """The dimensioned sidecar plus class counts from retained filings it does
    not yet cover. A filing the dataset already carries is read from the dataset,
    so nothing it settled can move. ``namespace=None`` files each count under its
    own taxonomy, for the audit's lookup by tag."""
    records = load(cache_dir, cik)
    if not records:
        return dimensioned
    covered = {e.get("accn") for taxo in ((dimensioned or {}).get("facts") or {}).values()
               for body in taxo.values() for entries in (body.get("units") or {}).values()
               for e in entries}
    added = [e for record in records if record["accession"] not in covered
             for e in record.get("entries") or ()]
    if not added:
        return dimensioned
    merged = json.loads(json.dumps(dimensioned or {"facts": {}}))
    for e in added:
        entry = {k: v for k, v in e.items() if k not in ("ns", "tag")}
        (merged.setdefault("facts", {}).setdefault(namespace or e["ns"], {})
         .setdefault(e["tag"], {"units": {}})["units"].setdefault("shares", []).append(entry))
    return merged


def newest_periodic_filing(submissions: dict) -> dict | None:
    recent = (submissions.get("filings") or {}).get("recent") or {}
    rows = []
    for position, accession in enumerate(recent.get("accessionNumber") or []):
        def at(field):
            values = recent.get(field) or []
            return values[position] if position < len(values) else ""
        if at("form") in PERIODIC_FORMS:
            rows.append({"accession": accession, "form": at("form"), "filed": at("filingDate"),
                         "acceptance": at("acceptanceDateTime"), "size": at("size")})
    return max(rows, key=lambda row: (row["filed"], row["accession"]), default=None)


def instance_document(index: dict) -> str | None:
    """The filing's XBRL instance: SEC's extracted `*_htm.xml` for Inline XBRL,
    otherwise the one instance among the archive's XML files."""
    names = [str(item.get("name") or "") for item in (index.get("directory") or {}).get("item") or ()]
    extracted = [n for n in names if n.endswith("_htm.xml")]
    if len(extracted) == 1:
        return extracted[0]
    plain = [n for n in names if n.endswith(".xml") and n != "FilingSummary.xml"
             and not n.endswith(("_cal.xml", "_def.xml", "_lab.xml", "_pre.xml"))]
    return plain[0] if len(plain) == 1 else None


def retain(edgar, cik: str, filing: dict) -> bool:
    """Fetch, retain and parse one filing's instance. A record with the same
    accession is reused only when SEC's acceptance time and size are unchanged
    and the retained bytes still match their hash; a filing ID alone does not
    prove the content is unchanged. Returns whether the retained evidence changed."""
    path = retained_path(edgar.cache_dir, cik)
    records = {r["accession"]: r for r in load(edgar.cache_dir, cik)}
    previous = records.get(filing["accession"])
    if previous and all(previous.get(k) == filing.get(k) for k in ("acceptance", "size")):
        return False
    base = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{filing['accession'].replace('-', '')}/")
    document = instance_document(edgar._get(base + "index.json"))
    if document is None:
        return False
    raw = edgar._request(base + document).content
    target = instance_path(edgar.cache_dir, cik, filing["accession"], document)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    record = {**filing, "document": document, "url": base + document,
              "sha256": hashlib.sha256(raw).hexdigest(), "byte_size": len(raw),
              "entries": parse_instance(raw, accession=filing["accession"],
                                        form=filing["form"], filed=filing["filed"])}
    changed = previous is None or previous.get("sha256") != record["sha256"]
    records[filing["accession"]] = record
    path.write_text(json.dumps({"filings": sorted(records.values(),
                                                  key=lambda r: r["filed"])}))
    return changed
