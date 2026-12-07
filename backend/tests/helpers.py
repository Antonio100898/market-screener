"""Synthetic companyfacts JSON, and the handful of shapes every normaliser test
builds on. Imported rather than repeated: a fixture copied into four files is a
fixture that drifts in three of them.
"""
from datetime import date, timedelta
from decimal import Decimal
import pytest
from screener.engine.normalize import UnsupportedFilerError, _fy_label, build_snapshot
def _reported(end: str, weeks: int = 6) -> str:
    """A filing date that comes AFTER the period it reports on.

    The engine drops a fact dated later than the filing that carries it, which is
    right — a company cannot report a quarter before it ends. A fixture with a fixed
    default filing date silently becomes invalid the moment its period runs past
    that date, and the test then passes or fails for a reason it never states. So
    the default is derived from the period instead of pinned.
    """
    return (date.fromisoformat(end) + timedelta(weeks=weeks)).isoformat()
def dur(start, end, val, form="10-K", accn="k-0", filed=None):
    return {"start": start, "end": end, "val": val, "accn": accn, "form": form,
            "filed": filed or _reported(end), "fy": 0, "fp": "FY"}
def inst(end, val, form="10-Q", accn="q-0", filed=None):
    return {"end": end, "val": val, "accn": accn, "form": form,
            "filed": filed or _reported(end), "fy": 0, "fp": "Q1"}
def tagdata(unit, entries):
    return {"units": {unit: entries}}
def facts_doc(gaap=None, dei=None):
    return {"facts": {"us-gaap": gaap or {}, "dei": dei or {}}}
EPS = [
    dur("2021-01-01", "2021-12-31", 3.0, accn="k21", filed="2022-02-15"),
    dur("2022-01-01", "2022-12-31", 3.5, accn="k22", filed="2023-02-15"),
    dur("2023-01-01", "2023-12-31", 4.0, accn="k23", filed="2024-02-15"),
    dur("2023-01-01", "2023-12-31", 4.1, accn="k24", filed="2025-02-15"),  # restated in FY2024 10-K
    dur("2024-01-01", "2024-12-31", 5.0, accn="k24", filed="2025-02-15"),
    dur("2025-01-01", "2025-12-31", 6.0, accn="k25", filed="2026-02-15"),
    dur("2026-01-01", "2026-03-31", 1.6, form="10-Q", accn="q126", filed="2026-05-05"),
    dur("2025-01-01", "2025-03-31", 1.4, form="10-Q", accn="q125", filed="2025-05-05"),
]
GAAP = {
    "EarningsPerShareDiluted": tagdata("USD/shares", EPS),
    "AssetsCurrent": tagdata("USD", [
        inst("2025-12-31", 280e9, form="10-K", accn="k25", filed="2026-02-15"),
        inst("2026-03-31", 300e9, accn="q126"),
    ]),
    "LiabilitiesCurrent": tagdata("USD", [inst("2026-03-31", 150e9, accn="q126")]),
    "Assets": tagdata("USD", [inst("2026-03-31", 1000e9, accn="q126")]),
    "Liabilities": tagdata("USD", [inst("2026-03-31", 400e9, accn="q126")]),
    "Goodwill": tagdata("USD", [inst("2025-12-31", 50e9, form="10-K", accn="k25", filed="2026-02-15")]),
    "IntangibleAssetsNetExcludingGoodwill": tagdata("USD", [inst("2026-03-31", 30e9, accn="q126")]),
    "CommonStockSharesOutstanding": tagdata("shares", [inst("2026-03-31", 10e9, accn="q126")]),
    "PaymentsOfDividendsCommonStock": tagdata("USD", [
        dur("2026-01-01", "2026-03-31", 2e9, form="10-Q", accn="q126", filed="2026-05-05"),
    ]),
}
def texts(snapshot):
    """Disclosure notes carry their kind now; the wording is what tests read."""
    return [n["text"] for n in snapshot.context_notes]
def build(gaap=GAAP):
    return build_snapshot("TEST", "0000000001", facts_doc(gaap))
OE_GAAP = {
    **GAAP,
    # The FY2025 return denominator requires the exact balance sheets at both
    # 2024-12-31 and 2025-12-31. The later quarter remains the snapshot date.
    "Assets": tagdata("USD", [
        inst("2024-12-31", 1000e9, form="10-K", accn="k24", filed="2025-02-15"),
        inst("2025-12-31", 1000e9, form="10-K", accn="k25", filed="2026-02-15"),
        inst("2026-03-31", 1000e9, accn="q126"),
    ]),
    "LiabilitiesCurrent": tagdata("USD", [
        inst("2024-12-31", 150e9, form="10-K", accn="k24", filed="2025-02-15"),
        inst("2025-12-31", 150e9, form="10-K", accn="k25", filed="2026-02-15"),
        inst("2026-03-31", 150e9, accn="q126"),
    ]),
    "DebtCurrent": tagdata("USD", [
        inst("2024-12-31", 0, form="10-K", accn="k24", filed="2025-02-15"),
        inst("2025-12-31", 0, form="10-K", accn="k25", filed="2026-02-15"),
        inst("2026-03-31", 0, accn="q126"),
    ]),
    "NetIncomeLoss": tagdata("USD", [
        dur("2025-01-01", "2025-12-31", 70e9, accn="k25", filed="2026-02-15")]),
    "OperatingIncomeLoss": tagdata("USD", [
        dur("2025-01-01", "2025-12-31", 100e9, accn="k25", filed="2026-02-15")]),
    "DepreciationDepletionAndAmortization": tagdata("USD", [
        dur("2025-01-01", "2025-12-31", 12e9, accn="k25", filed="2026-02-15")]),
    "IncomeTaxExpenseBenefit": tagdata("USD", [
        dur("2025-01-01", "2025-12-31", 20e9, accn="k25", filed="2026-02-15")]),
    "PaymentsToAcquirePropertyPlantAndEquipment": tagdata("USD", [
        dur("2025-01-01", "2025-12-31", 12e9, accn="k25", filed="2026-02-15")]),
    "NetCashProvidedByUsedInOperatingActivities": tagdata("USD", [
        dur("2025-01-01", "2025-12-31", 75e9, accn="k25", filed="2026-02-15")]),
    "CashAndCashEquivalentsAtCarryingValue": tagdata("USD", [
        inst("2024-12-31", 40e9, form="10-K", accn="k24", filed="2025-02-15"),
        inst("2025-12-31", 40e9, form="10-K", accn="k25", filed="2026-02-15"),
        inst("2026-03-31", 40e9, accn="q126"),
    ]),
    # Missing is not zero: the cash-excluded return requires a filed zero for
    # short-term investments at both denominator dates.
    "ShortTermInvestments": tagdata("USD", [
        inst("2024-12-31", 0, form="10-K", accn="k24", filed="2025-02-15"),
        inst("2025-12-31", 0, form="10-K", accn="k25", filed="2026-02-15"),
        inst("2026-03-31", 0, accn="q126"),
    ]),
}
def _yr(y, val, filed, accn):
    return dur(f"{y}-01-01", f"{y}-12-31", val, accn=accn, filed=filed)
REVENUE = [
    # pre-606 element carries the old years, ending right where the new one begins
    dur("2021-01-01", "2021-12-31", 140e9, accn="k21", filed="2022-02-15"),
    dur("2022-01-01", "2022-12-31", 150e9, accn="k22", filed="2023-02-15"),
    dur("2023-01-01", "2023-12-31", 160e9, accn="k23", filed="2024-02-15"),
]
REVENUE_606 = [
    # ...and the ASC 606 element takes over without overlap
    dur("2024-01-01", "2024-12-31", 180e9, accn="k24", filed="2025-02-15"),
    dur("2025-01-01", "2025-12-31", 200e9, accn="k25", filed="2026-02-15"),
    dur("2026-01-01", "2026-03-31", 60e9, form="10-Q", accn="q126", filed="2026-05-05"),
    dur("2025-01-01", "2025-03-31", 40e9, form="10-Q", accn="q125", filed="2025-05-05"),
]
def dimensioned(tag, unit, entries):
    return {"facts": {"us-gaap": {tag: {"units": {unit: entries}}}}}
def classed_entry(start, end, val, segments, accn="k25", form="10-K", filed="2026-02-15"):
    return {"start": start, "end": end, "val": val, "accn": accn, "form": form,
            "filed": filed, "fy": 0, "fp": "FY", "segments": segments}
def _years(tag, unit, values, instant=False):
    out = []
    for year, value in values.items():
        if instant:
            out.append(inst(f"{year}-12-31", value, form="10-K", accn=f"k{year}",
                            filed=f"{year + 1}-02-15"))
        else:
            out.append(dur(f"{year}-01-01", f"{year}-12-31", value, accn=f"k{year}",
                           filed=f"{year + 1}-02-15"))
    return tagdata(unit, out)
def annual_10k(tag, values, gaap):
    """One fiscal-year duration series, as a 10-K states it."""
    gaap[tag] = tagdata("USD", [
        dur(f"{y}-01-01", f"{y}-12-31", v, accn=f"k{y}", filed=f"{y + 1}-02-15")
        for y, v in values.items()])
    return gaap
def deferred_tax_gaap(**tags):
    """Base facts with a profitable FY2025, plus whatever the footnote says."""
    gaap = dict(GAAP)
    annual_10k("NetIncomeLoss", {2024: 800e6, 2025: 1000e6}, gaap)
    for tag, entries in tags.items():
        gaap[tag] = tagdata("USD", entries)
    return gaap
def k25(end, val):
    return inst(end, val, form="10-K", accn="k25", filed="2026-02-15")
def _yr(year, val, filed, accn):
    return dur(f"{year}-01-01", f"{year}-12-31", val, accn=accn, filed=filed)
def _shares(year, val, filed, accn):
    return dur(f"{year}-01-01", f"{year}-12-31", val, accn=accn, filed=filed)
JUNE_FILER = {
    # a Microsoft-shaped calendar: fiscal 2025 closes 2025-06-30, its 10-K lands
    # in August, and fiscal 2026 closes a year later
    "EarningsPerShareDiluted": tagdata("USD/shares", [
        dur("2023-07-01", "2024-06-30", 11.0, accn="k24", filed="2024-08-01"),
        dur("2024-07-01", "2025-06-30", 13.0, accn="k25", filed="2025-08-01"),
        dur("2025-07-01", "2026-06-30", 15.0, accn="k26", filed="2026-08-01"),
        # the quarters a reader standing on 2026-06-30 could already see
        dur("2025-07-01", "2025-09-30", 3.5, form="10-Q", accn="q126", filed="2025-10-25"),
        dur("2024-07-01", "2024-09-30", 3.0, form="10-Q", accn="q125", filed="2024-10-25"),
    ]),
    "Assets": tagdata("USD", [
        inst("2024-06-30", 460e9, form="10-K", accn="k24", filed="2024-08-01"),
        inst("2025-06-30", 500e9, form="10-K", accn="k25", filed="2025-08-01"),
        inst("2026-06-30", 560e9, form="10-K", accn="k26", filed="2026-08-01"),
    ]),
}
def _dimensioned(entries):
    return {"facts": {"us-gaap": {"PreferredStockSharesOutstanding": tagdata("shares", entries)}}}
CONVERTING = dict(GAAP) | {
    "CommonStockSharesOutstanding": tagdata("shares", [inst("2026-03-31", 20e9, accn="q126")]),
    "ConvertiblePreferredStockSharesIssuedUponConversion": tagdata("shares", [
        inst("2026-03-31", 4e9, accn="q126")]),
}


def ixbrl_cover(*classes, cik="0000000001"):
    """A minimal Inline-XBRL main document whose cover tags the given classes.

    Each class is ``(member, title, symbol)``; ``member`` None means no share-class
    dimension, ``symbol`` None means no TradingSymbol tag for that class.
    """
    from html import escape
    contexts, facts = [], []
    for position, (member, title, symbol) in enumerate(classes):
        segment = (
            "<xbrli:segment><xbrldi:explicitMember dimension=\"us-gaap:StatementClassOfStockAxis\">"
            f"{member}</xbrldi:explicitMember></xbrli:segment>" if member else ""
        )
        contexts.append(
            f"<xbrli:context id=\"c{position}\"><xbrli:entity>"
            f"<xbrli:identifier scheme=\"http://www.sec.gov/CIK\">{cik}</xbrli:identifier>"
            f"{segment}</xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>"
            "<xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>"
        )
        if title is not None:
            facts.append(f"<ix:nonNumeric name=\"dei:Security12bTitle\" contextRef=\"c{position}\">"
                         f"{escape(title)}</ix:nonNumeric>")
        if symbol is not None:
            facts.append(f"<ix:nonNumeric name=\"dei:TradingSymbol\" contextRef=\"c{position}\">"
                         f"{escape(symbol)}</ix:nonNumeric>")
    return (
        "<html xmlns=\"http://www.w3.org/1999/xhtml\" xmlns:ix=\"http://www.xbrl.org/2013/inlineXBRL\" "
        "xmlns:xbrli=\"http://www.xbrl.org/2003/instance\" xmlns:xbrldi=\"http://xbrl.org/2006/xbrldi\" "
        "xmlns:dei=\"http://xbrl.sec.gov/dei/2024\" xmlns:us-gaap=\"http://fasb.org/us-gaap/2024\">"
        "<body><div style=\"display:none\"><ix:header><ix:resources>"
        + "".join(contexts) + "</ix:resources></ix:header></div><table><tr><td>"
        + "</td><td>".join(facts) + "</td></tr></table></body></html>"
    ).encode()


# --- Source storage fixtures -------------------------------------------------
# The engine reads every downloaded source file from storage
# (screener.storage.source_files); tests put their fixtures there the way the
# downloaders do: under the real source URL, kind and filing keys.

def source_files():
    """This test's own empty storage (conftest points SCREENER_SOURCE_ROOT at it)."""
    from screener.storage.source_files import open_local
    return open_local()


def store_company_facts(files, cik: str, facts) -> None:
    """SEC Company Facts for one 10-digit CIK, as ``EdgarClient.company_facts`` stores it."""
    import json
    from screener.sources.edgar import FACTS_URL
    data = facts if isinstance(facts, bytes) else json.dumps(facts).encode()
    files.put(data, url=FACTS_URL.format(cik=cik), kind="sec_company_facts", company=cik)


def store_ticker_list(files, mapping) -> None:
    """SEC company_tickers.json, as ``EdgarClient.ticker_list`` stores it."""
    import json
    from screener.sources.edgar import TICKER_MAP_URL
    data = mapping if isinstance(mapping, bytes) else json.dumps(mapping).encode()
    files.put(data, url=TICKER_MAP_URL, kind="sec_ticker_list")


def store_main_document(files, cik: str, accession: str, document: str, data: bytes, *,
                        form: str | None = None, filed: str | None = None) -> None:
    """A filing's main document, as ``EdgarClient.main_document`` stores it."""
    from screener.sources.edgar import ARCHIVE_URL
    url = ARCHIVE_URL.format(cik=int(cik), folder=accession.replace("-", ""), document=document)
    files.put(data, url=url, kind="sec_main_document", company=cik,
              accession=accession, form=form, filed=filed)


def store_edinet_archive(files, record: dict, archive: bytes) -> None:
    """An EDINET XBRL archive with its list record, as ``EdinetClient.xbrl_archive`` stores it."""
    document = record["docID"]
    files.put(archive, url=f"https://api.edinet-fsa.go.jp/api/v2/documents/{document}?type=1",
              kind="edinet_archive", company=record["edinetCode"], accession=document,
              form=record.get("docTypeCode"),
              filed=str(record.get("submitDateTime") or "")[:10], metadata=record)


def store_edinet_list(files, filing_date: str, results: list[dict]) -> None:
    """One closed day's EDINET filing list, as ``EdinetClient.documents_on`` stores it."""
    import json
    from screener.sources.edinet import withdrawn_documents
    body = json.dumps({"metadata": {"status": "200"}, "results": results}).encode()
    files.put(body, url=f"https://api.edinet-fsa.go.jp/api/v2/documents.json?date={filing_date}&type=2",
              kind="edinet_daily_list", filed=filing_date,
              metadata={"withdrawn": sorted(withdrawn_documents(results))})


def store_dera_sidecar(files, cik: str, sidecar) -> None:
    """A company's DERA dimensioned sidecar, as ``dera.merge_into_sidecars`` stores it."""
    import json
    from screener.sources import dera
    data = sidecar if isinstance(sidecar, bytes) else json.dumps(sidecar).encode()
    files.put(data, url=f"derived:{dera.SIDECAR_KIND}/{cik}", kind=dera.SIDECAR_KIND, company=cik,
              metadata={"quarters": list((sidecar or {}).get("quarters") or ())
                        if isinstance(sidecar, dict) else []})


def store_filing_shares_instance(files, cik: str, filing: dict, document: str, data: bytes) -> None:
    """A periodic filing's XBRL instance, as ``filing_shares.retain`` stores it.
    ``filing`` is the submissions row: accession, form, filed (acceptance, size optional)."""
    from screener.sources import filing_shares
    url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
           f"{filing['accession'].replace('-', '')}/{document}")
    files.put(data, url=url, kind=filing_shares.KIND, company=cik, accession=filing["accession"],
              form=filing.get("form"), filed=filing.get("filed"),
              metadata={**filing, "document": document})


def store_inline_file(files, cik: str, accession: str, document: str, data: bytes) -> str:
    """One Inline-XBRL filing file under its SEC archive URL; returns the URL."""
    from screener.sources import inline_xbrl
    url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
           f"{accession.replace('-', '')}/{document}")
    files.put(data, url=url, kind=inline_xbrl.FILE_KIND, company=f"{int(cik):010d}",
              accession=accession)
    return url
