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

import json
import xml.etree.ElementTree as ET

PERIODIC_FORMS = frozenset(("10-Q", "10-K", "20-F", "40-F"))
_TAGS = {("us-gaap", "CommonStockSharesOutstanding"),
         ("dei", "EntityCommonStockSharesOutstanding")}
_XBRLI = "{http://www.xbrl.org/2003/instance}"
_XBRLDI = "{http://xbrl.org/2006/xbrldi}"
KIND = "sec_filing_shares_instance"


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


def load(files, cik: str) -> list[dict]:
    """Every stored filing instance of the company, newest version per filing, as
    records: the filing's details, where it came from, and the counts it states."""
    latest = {}
    for stored in files.all(KIND, cik):  # newest first
        latest.setdefault(stored.accession, stored)
    records = []
    for stored in latest.values():
        details = json.loads(stored.metadata or "{}")
        records.append({**details, "url": stored.url, "sha256": stored.sha256,
                        "byte_size": stored.size,
                        "entries": parse_instance(files.read(stored), accession=stored.accession,
                                                  form=details.get("form", ""),
                                                  filed=details.get("filed", ""))})
    return sorted(records, key=lambda record: record.get("filed") or "")


# The namespace derive reads filing class counts under. They are kept apart from
# the dataset's own facts so they can only ever fill a share total: added to the
# dataset's namespaces, Berkshire's new class members made its registered class
# ambiguous and withheld every year of its EPS.
NAMESPACE = "filing-shares"


def with_filing_shares(dimensioned: dict | None, files, cik: str, *,
                       namespace: str | None = NAMESPACE) -> dict | None:
    """The dimensioned sidecar plus class counts from retained filings it does
    not yet cover. A filing the dataset already carries is read from the dataset,
    so nothing it settled can move. ``namespace=None`` files each count under its
    own taxonomy, for the audit's lookup by tag."""
    records = load(files, cik)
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
    """Fetch and store one filing's instance. A stored instance of the same
    accession is reused only when SEC's acceptance time and size are unchanged;
    a filing ID alone does not prove the content is unchanged. Returns whether
    the stored evidence changed."""
    previous = edgar.files.filing(KIND, filing["accession"])
    details = json.loads(previous.metadata or "{}") if previous is not None else {}
    if previous and all(details.get(k) == filing.get(k) for k in ("acceptance", "size")):
        return False
    base = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{filing['accession'].replace('-', '')}/")
    document = instance_document(json.loads(edgar.fetch(base + "index.json").data))
    if document is None:
        return False
    raw = edgar.fetch(base + document).data
    stored = edgar.files.put(raw, url=base + document, kind=KIND, company=cik,
                             accession=filing["accession"], form=filing["form"],
                             filed=filing["filed"], metadata={**filing, "document": document})
    return previous is None or previous.sha256 != stored.sha256
