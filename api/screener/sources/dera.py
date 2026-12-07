"""SEC Financial Statement Data Sets — the facts Company Facts cannot express.

The Company Facts API returns only undimensioned facts from the standard
taxonomies, so two kinds of reported figure never reach us: anything qualified
by a dimension (KKR's earnings per share carry `ClassOfStock=CommonStock`, and
the API drops them), and anything an issuer defined in its own namespace.

SEC's quarterly datasets carry both, already normalised, one file per quarter —
which is why this reads them instead of parsing Inline XBRL out of the filings.
The cost is a publication lag of about a month after quarter end, so these
facts supplement Company Facts and never replace it as the freshness source.

Layer 1 only: this fetches and reshapes, and decides nothing. Which dimension
member represents the company is a normalisation question, answered upstream.
"""
from __future__ import annotations

import csv
import io
import json
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import edgar as edgar_errors

DATASET_URL = "https://www.sec.gov/files/dera/data/financial-statement-data-sets/{quarter}.zip"
# co-registrant rows describe a subsidiary that files alongside the parent, not
# the consolidated company the screen is about
_PARENT_ONLY = ""


@dataclass(frozen=True)
class Quarter:
    year: int
    q: int

    def __str__(self) -> str:
        return f"{self.year}q{self.q}"

    def next(self) -> "Quarter":
        return Quarter(self.year + 1, 1) if self.q == 4 else Quarter(self.year, self.q + 1)


def parse_quarter(text: str) -> Quarter:
    year, _, q = text.lower().partition("q")
    return Quarter(int(year), int(q))


def quarters_through(start: Quarter, end: Quarter) -> list[Quarter]:
    out, cur = [], start
    while (cur.year, cur.q) <= (end.year, end.q):
        out.append(cur)
        cur = cur.next()
    return out


def latest_published(today: date) -> Quarter:
    """The immediately preceding, fully closed quarter.

    Publication normally follows quarter-end by several weeks.  ``download``
    treats a still-unpublished candidate's 404 as an ordinary stop condition, so
    lagging by a second whole quarter here only makes fresh dimensioned filings
    invisible after SEC has actually published them.
    """
    q = (today.month - 1) // 3 + 1
    year = today.year
    q -= 1
    if q == 0:
        q, year = 4, year - 1
    return Quarter(year, q)


KIND = "sec_dera_quarter"
SIDECAR_KIND = "dera_sidecar"  # built by this module from the quarterly data sets


def download(quarter: Quarter, edgar) -> bytes | None:
    """The zip for one quarter, from storage or SEC. Datasets are immutable once
    published; None while SEC has not published it."""
    stored = edgar.files.filing(KIND, str(quarter))
    if stored is not None:
        return edgar.files.read(stored)
    url = DATASET_URL.format(quarter=quarter)
    try:
        data = edgar.fetch(url).data
    except edgar_errors.NoXbrlDataError:  # SEC answers 404 until it publishes
        return None
    edgar.files.put(data, url=url, kind=KIND, accession=str(quarter))
    return data


def _period(ddate: str, qtrs: str) -> tuple[str | None, str]:
    """DERA states a period end and a length in quarters; the rest of the code
    speaks start/end, so reconstruct it. Length 0 means a balance-sheet instant.

    DERA rounds every end date to a month end, so a period starts on the first
    day of the month after the month end N quarters earlier.
    """
    end = date(int(ddate[:4]), int(ddate[4:6]), int(ddate[6:8]))
    n = int(qtrs)
    if n == 0:
        return None, end.isoformat()
    months = end.year * 12 + end.month - 1 - n * 3 + 1
    start = date(months // 12, months % 12 + 1, 1)
    return start.isoformat(), end.isoformat()


def harvest(zip_path: Path, ciks: set[str], tags: frozenset[str],
            per_share_tags: frozenset[str] = frozenset(),
            extension_floor: float = 1e8) -> dict[str, dict]:
    """Facts for the companies and concepts we care about, in companyfacts shape.

    Returns {cik: {"facts": {namespace: {tag: {"units": {unit: [entry, ...]}}}}}},
    every entry carrying its `segments` string so a later layer can decide what
    the dimension means. Issuer-extension facts are kept when material, under
    their own namespace, so they can be disclosed rather than computed with.
    """
    out: dict[str, dict] = {}
    with zipfile.ZipFile(zip_path) as z:
        submissions: dict[str, tuple[str, str, str]] = {}
        with z.open("sub.txt") as fh:
            for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"),
                                      delimiter="\t"):
                cik = str(int(row["cik"])).zfill(10)
                if cik in ciks:
                    submissions[row["adsh"]] = (cik, row.get("form", ""), row.get("filed", ""))
        if not submissions:
            return out
        with z.open("num.txt") as fh:
            for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"),
                                      delimiter="\t"):
                sub = submissions.get(row["adsh"])
                if sub is None or row.get("coreg", "") != _PARENT_ONLY:
                    continue
                value = row.get("value", "")
                if not value:
                    continue
                tag, version = row["tag"], row.get("version", "")
                # DERA writes the IFRS taxonomy version as ``ifrs/2024`` while
                # Company Facts calls the same standard namespace ``ifrs-full``.
                # Treating ``ifrs/`` as an issuer extension dropped every small
                # per-share fact at the extension materiality floor.
                is_ifrs = version.startswith(("ifrs/", "ifrs-full"))
                standard = version.startswith(("us-gaap", "dei", "srt")) or is_ifrs
                if standard:
                    if tag not in tags:
                        continue
                else:
                    try:
                        # Explicitly allowlisted statement concepts remain useful
                        # below the generic extension materiality floor. FUSB's
                        # $1.581m cash-flow D&A is the exact statement row; its
                        # standard-taxonomy fact is only a rounded note disclosure
                        # whose Inline-XBRL scale was lost in the later filing.
                        if tag not in tags and abs(float(value)) < extension_floor:
                            continue
                    except ValueError:
                        continue
                cik, form, filed = sub
                start, end = _period(row["ddate"], row["qtrs"])
                unit = row.get("uom", "")
                if unit == "USD" and tag in per_share_tags:
                    unit = "USD/shares"  # DERA states the unit as USD for per-share concepts
                entry = {"end": end, "val": float(value), "accn": row["adsh"],
                         "form": form, "filed": _iso(filed), "fy": 0, "fp": "FY",
                         "segments": row.get("segments", ""),
                         # DERA rounds the true period end to the nearest month end
                         "end_rounded_to_month": True}
                if start is not None:
                    entry["start"] = start
                namespace = ("ifrs-full" if is_ifrs else version.split("/", 1)[0]
                             if standard else f"ext:{version}")
                facts = out.setdefault(cik, {"facts": {}})["facts"]
                entries = facts.setdefault(namespace, {}).setdefault(tag, {"units": {}}) \
                               .setdefault("units", {}).setdefault(unit, [])
                entries.append(entry)
    return out


def _iso(filed: str) -> str:
    return f"{filed[:4]}-{filed[4:6]}-{filed[6:8]}" if len(filed) == 8 else filed


def _repaired(sidecar: dict) -> dict:
    """Bring entries written by older code to the current contract.

    Every DERA end date is a month end, so every true start is the first day of
    a month. Older code could start a period on the 29th to 31st of the month
    before; such a start moves to the first day of the next month. Every entry
    also states that its end date was rounded to a month end.
    """
    for tags in (sidecar.get("facts") or {}).values():
        for data in tags.values():
            for entries in (data.get("units") or {}).values():
                for entry in entries:
                    start = entry.get("start")
                    if start and not start.endswith("-01"):
                        day = date.fromisoformat(start)
                        months = day.year * 12 + day.month
                        entry["start"] = date(months // 12, months % 12 + 1, 1).isoformat()
                    entry["end_rounded_to_month"] = True
    return sidecar


def _sidecar_url(cik: str) -> str:
    return f"derived:{SIDECAR_KIND}/{cik}"


def merge_into_sidecars(harvested: dict[str, dict], files, quarter: Quarter) -> set[str]:
    """Accumulate quarters into one stored sidecar per company. A filing appears in
    every quarter that carries it, so entries are deduplicated on what identifies a
    fact: its accession, period, unit and dimensions. A changed sidecar is stored as
    a new version."""
    changed: set[str] = set()
    for cik, doc in harvested.items():
        stored = files.latest(SIDECAR_KIND, cik)
        before = files.read(stored) if stored is not None else None
        existing = {"facts": {}, "quarters": []}
        if before is not None:
            try:
                existing = _repaired(json.loads(before))
            except ValueError:
                pass
        for namespace, tags in doc["facts"].items():
            for tag, data in tags.items():
                for unit, entries in data["units"].items():
                    target = (existing.setdefault("facts", {}).setdefault(namespace, {})
                              .setdefault(tag, {"units": {}}).setdefault("units", {})
                              .setdefault(unit, []))
                    seen = {(e.get("accn"), e.get("start"), e.get("end"), e.get("segments"))
                            for e in target}
                    for e in entries:
                        key = (e.get("accn"), e.get("start"), e.get("end"), e.get("segments"))
                        if key not in seen:
                            target.append(e)
                            seen.add(key)
        quarters = set(existing.get("quarters") or ()) | {str(quarter)}
        existing["quarters"] = sorted(quarters)
        encoded = json.dumps(_repaired(existing), separators=(",", ":")).encode()
        if encoded != before:
            files.put(encoded, url=_sidecar_url(cik), kind=SIDECAR_KIND, company=cik,
                      metadata={"quarters": existing["quarters"]})
            changed.add(cik)
    return changed


def load_sidecar(files, cik: str) -> dict | None:
    stored = files.latest(SIDECAR_KIND, cik)
    if stored is None:
        return None
    try:
        return _repaired(json.loads(files.read(stored)))
    except ValueError:
        return None
