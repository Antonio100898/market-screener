"""SEC Insider Transactions Data Sets — Forms 3, 4 and 5 as quarterly tables.

Each director's and officer's current holding is the common stock their latest
ownership filing reports after its last transaction. SEC never records when a
person leaves, so the caller judges staleness from the filing dates kept here.

Layer 1 only: this fetches and reshapes one person's latest filing per issuer.
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

PAGE_URL = "https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets"
FIRST_QUARTER = "2016q1"
STALE_AFTER = timedelta(days=730)
# Non-derivative rows also carry preferred stock, units and depositary receipts;
# only the issuer's common or ordinary shares compare with shares outstanding.
_COMMON = re.compile(r"common|ordinary|capital stock", re.I)
_NOT_COMMON = re.compile(r"preferred|unit|depositary", re.I)
_QUARTER_ZIP = re.compile(r'href="([^"]*/(\d{4}q[1-4])_form345\.zip)"')


def quarter_urls(user_agent: str, first: str = FIRST_QUARTER) -> dict[str, str]:
    """Published quarters, read from SEC's own index: the path has moved before."""
    page = httpx.get(PAGE_URL, headers={"User-Agent": user_agent},
                     timeout=30, follow_redirects=True)
    page.raise_for_status()
    return {quarter: f"https://www.sec.gov{href}" if href.startswith("/") else href
            for href, quarter in _QUARTER_ZIP.findall(page.text) if quarter >= first}


def download(quarter: str, url: str, cache_dir: Path, user_agent: str) -> Path:
    """One quarter's zip, cached; a published quarter does not change."""
    path = cache_dir / f"insiders_{quarter}.zip"
    if path.exists() and path.stat().st_size > 0:
        return path
    tmp = path.with_suffix(".part")
    with httpx.stream("GET", url, headers={"User-Agent": user_agent},
                      timeout=None, follow_redirects=True) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)
    tmp.replace(path)
    return path


def _rows(bundle: zipfile.ZipFile, name: str):
    with bundle.open(name) as fh:
        yield from csv.DictReader(io.TextIOWrapper(fh, "utf-8", errors="replace"),
                                  delimiter="\t", quoting=csv.QUOTE_NONE)


def _iso(text: str) -> str:
    return datetime.strptime(text, "%d-%b-%Y").date().isoformat()


def _shares(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def share_class(title: str) -> str:
    """The class a security title names: "a" for "Class A Common Stock", and
    "common" for a title that names no class ("Common Stock, $0.01 par")."""
    found = re.search(r"\b(?:class|series)\s+([a-z0-9]+)\b", (title or "").lower())
    return found.group(1) if found else "common"


def _nature(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _period_of(row: dict, filed: str) -> str:
    try:
        return _iso(row.get("PERIOD_OF_REPORT") or "")
    except ValueError:
        return filed


# Form 3 states every holding; a filing marked "no securities owned" states none.
_COMPLETE_FORMS = {"3", "3/A"}


def fold(zip_path: Path, issuers: set[str], latest: dict) -> None:
    """Merge one quarter into `latest`, keyed (issuer CIK, owner CIK).

    Each entry keeps the person's newest filing (role, title, date) and, apart,
    every common-stock position they have reported: one per share class,
    ownership form (direct or indirect) and nature of indirect ownership. A
    Form 4 reports only the positions it changes, so a position stands until a
    later filing reports it again; a Form 3, or a filing that says no
    securities are owned, replaces every older position.

    Filings are ordered by the period they report, then by filing date, then by
    accession. A late filing or an amendment about an earlier period therefore
    replaces only the positions it reports, and never a later report of them.
    """
    with zipfile.ZipFile(zip_path) as bundle:
        filings = {}
        for r in _rows(bundle, "SUBMISSION.tsv"):
            if r["ISSUERCIK"] in issuers:
                filed = _iso(r["FILING_DATE"])
                filings[r["ACCESSION_NUMBER"]] = {
                    "issuer": r["ISSUERCIK"], "filed": filed,
                    "period": _period_of(r, filed),
                    "form": r["DOCUMENT_TYPE"], "positions": {},
                    "none_owned": r["NO_SECURITIES_OWNED"] in ("1", "true")}
        # Holdings first, then transactions in filing order: for one position the
        # amount after the last transaction is what the person holds now.
        trans = sorted((r for r in _rows(bundle, "NONDERIV_TRANS.tsv")
                        if r["ACCESSION_NUMBER"] in filings),
                       key=lambda r: (_iso(r["TRANS_DATE"]) if r["TRANS_DATE"] else "",
                                      int(r["NONDERIV_TRANS_SK"] or 0)))
        for r in [*_rows(bundle, "NONDERIV_HOLDING.tsv"), *trans]:
            filing = filings.get(r["ACCESSION_NUMBER"])
            title = r["SECURITY_TITLE"]
            if filing is None or not _COMMON.search(title) or _NOT_COMMON.search(title):
                continue
            kind = r["DIRECT_INDIRECT_OWNERSHIP"]
            nature = _nature(r["NATURE_OF_OWNERSHIP"]) if kind == "I" else ""
            filing["positions"][(share_class(title), kind, nature)] = _shares(
                r["SHRS_OWND_FOLWNG_TRANS"])
        for r in _rows(bundle, "REPORTINGOWNER.tsv"):
            filing = filings.get(accn := r["ACCESSION_NUMBER"])
            if filing is None:
                continue
            entry = latest.setdefault((filing["issuer"], r["RPTOWNERCIK"]), {})
            if (filing["filed"], accn) >= entry.get("last_order", ("",)):
                entry.update(last_order=(filing["filed"], accn), last_filed=filing["filed"],
                             name=r["RPTOWNERNAME"], title=r["RPTOWNER_TITLE"] or None,
                             relationship=r["RPTOWNER_RELATIONSHIP"])
            _apply(entry, filing, accn)


def _apply(entry: dict, filing: dict, accn: str) -> None:
    order = (filing["period"], filing["filed"], accn)
    positions = entry.setdefault("positions", {})
    if filing["none_owned"] or filing["form"] in _COMPLETE_FORMS:
        if order > entry.get("complete_order", ("",)):
            entry["complete_order"] = order
        for key in [key for key, held in positions.items() if held["order"] < order]:
            del positions[key]
    if order < entry.get("complete_order", ("",)):
        return
    for key, shares in filing["positions"].items():
        if key in positions and positions[key]["order"] > order:
            continue
        for older in [k for k, held in positions.items()
                      if held["order"] < order and _same_position(k, key)]:
            del positions[older]
        positions[key] = {"shares": shares, "order": order, "filed": filing["filed"],
                          "accn": accn, "form": filing["form"]}
    if filing["none_owned"] or filing["positions"]:
        if order >= entry.get("reported", (("",), None))[0]:
            entry["reported"] = (order, filing["form"])


def _same_position(a: tuple, b: tuple) -> bool:
    """Whether two reported positions may be the same holding.

    Filers word one holding differently over time: "Common Stock" one month and
    "Class A Common Stock" the next, or an indirect holding with and without its
    nature. A title naming no class, or an indirect holding naming no nature,
    is therefore the same position as any in that class or of that kind, so a
    newer report of either replaces the older one instead of adding to it.
    """
    (class_a, kind_a, nature_a), (class_b, kind_b, nature_b) = a, b
    return (kind_a == kind_b
            and (class_a == class_b or "common" in (class_a, class_b))
            and (nature_a == nature_b or "" in (nature_a, nature_b)))


def _holding(positions: dict, wanted: str | None) -> dict:
    """The holding in the screened class; the indirect part is stated.

    Positions in one class, or in the class the screened security names, are
    counted. When a person holds several classes and none of them is
    identifiably the screened one, all are counted and the holding is marked
    `mixed_classes`, so the total cannot be compared with shares outstanding.
    A position reported without a share amount leaves the holding unknown.
    The figure is dated by the oldest filing it rests on.
    """
    held = dict(positions)
    classes = {key[0] for key in held}
    mixed = False
    if len(classes) > 1:
        if wanted in classes and "common" not in classes - {wanted}:
            held = {key: p for key, p in held.items() if key[0] == wanted}
        else:
            mixed = True
    if not held:
        return {"shares": 0.0, "indirect_shares": 0.0, "mixed_classes": False}
    oldest = min(held.values(), key=lambda p: p["order"])
    out = {"filed": oldest["filed"], "accn": oldest["accn"], "form": oldest["form"],
           "mixed_classes": mixed}
    if any(p["shares"] is None for p in held.values()):
        return out | {"shares": None, "indirect_shares": None}
    indirect = sum(p["shares"] for (_, kind, _), p in held.items() if kind == "I")
    return out | {"shares": sum(p["shares"] for p in held.values()),
                  "indirect_shares": indirect}


def management(latest: dict, class_titles: dict[str, str] | None = None) -> list[dict]:
    """Directors and officers only; pure ten-percent owners are not management.

    `class_titles` maps an issuer CIK to the registered title of the screened
    security (its cover-page class), which picks the share class to count.
    """
    out = []
    for (issuer, owner), e in latest.items():
        roles = set((e.get("relationship") or "").split(","))
        if not roles & {"Director", "Officer"}:
            continue
        title = e["title"] or ("Director" if "Director" in roles else "Officer")
        holding = {}
        if e.get("reported"):
            title_of_class = (class_titles or {}).get(issuer)
            holding = _holding(e.get("positions") or {},
                               share_class(title_of_class) if title_of_class else None)
            if "filed" not in holding:
                # nothing held: dated by the latest filing that said so
                (_, filed, accn), form = e["reported"]
                holding |= {"filed": filed, "accn": accn, "form": form}
        out.append({"cik": issuer, "source": "SEC", "person": owner, "name": e["name"],
                    "title": title,
                    "shares": holding.get("shares"),
                    "indirect_shares": holding.get("indirect_shares"),
                    "mixed_classes": holding.get("mixed_classes", False),
                    "filed": holding.get("filed"), "accn": holding.get("accn"),
                    "form": holding.get("form"), "last_filed": e["last_filed"]})
    return out


def summary(people: list[dict], shares_outstanding: float | None,
            today: date | None = None) -> dict | None:
    """The company-page record: counted people, possibly former people, total.

    A US person whose latest filing is over two years old may have left, so is
    listed apart and not counted. An unknown holding is never added as zero:
    the total covers known holdings and says how many are unknown.

    SEC filings report the same shares more than once: a joint filing lists
    one set of shares for all its owners, and several insiders each report
    the block an entity they share holds (JBS at Pilgrim's Pride) as indirect.
    So a filing's direct shares are added once and an indirect block of the
    same size is added once. An EDINET report states each person's own holding.
    A total above shares outstanding still overlaps, or predates a share split,
    and a total that adds several share classes compares with no single count
    of shares outstanding, so in both cases the percent is withheld and the
    reason is stated.
    """
    if not people:
        return None
    shown = ("name", "title", "shares", "indirect_shares", "filed", "accn", "form",
             "last_filed")
    cutoff = ((today or date.today()) - STALE_AFTER).isoformat()
    current, former = [], []
    for p in sorted(people, key=lambda p: (-(p["shares"] or 0), p["name"])):
        stale = p["source"] == "SEC" and p["last_filed"] < cutoff
        (former if stale else current).append(p)
    counted = {}
    for p in current:
        if p["shares"] is None:
            continue
        if p["source"] != "SEC":
            counted[(p["accn"], p["person"])] = p["shares"]
            continue
        counted[p["accn"]] = p["shares"] - p["indirect_shares"]
        if p["indirect_shares"]:
            counted[("indirect", p["indirect_shares"])] = p["indirect_shares"]
    total = sum(counted.values()) if counted else None
    percent = (100 * total / shares_outstanding
               if total is not None and shares_outstanding else None)
    mixed = any(p.get("mixed_classes") and p["shares"] is not None for p in current)
    reason = ("the total adds several share classes" if mixed and percent is not None else
              "the total exceeds shares outstanding" if percent is not None and percent > 100
              else None)
    return {
        "source": people[0]["source"],
        "people": [{k: p[k] for k in shown} for p in current],
        "possibly_former": [{k: p[k] for k in shown} for p in former],
        "total_shares": total,
        "unknown_holdings": sum(p["shares"] is None for p in current),
        "percent_of_outstanding": None if reason else percent,
        "percent_withheld": reason is not None,
        "percent_withheld_reason": reason,
    }
