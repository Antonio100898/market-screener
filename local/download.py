"""Download SEC and EDINET source files into local storage.

For every SEC company on SEC's ticker list: its filing list, its Company Facts and
the main document of its annual reports (10-K, 20-F, 40-F and amendments). For
every TSE-listed company: its EDINET annual report archives. Without ``--history``
only each company's latest annual report is downloaded; with it, every one.

Files go through ``local.object_store`` (compressed, by checksum). The index
``local/data/index.db`` records which file is which: source URL, company, filing,
form, date and checksum. A filing never changes, so a filing already indexed is
not downloaded again; lists and Company Facts change, so each run fetches them and
indexes every new version.

Run from the repo root:
    api/.venv/bin/python -m local.download [--history] [--only sec|edinet] [--limit N]
EDINET needs EDINET_API_KEY in the environment; without it EDINET is skipped.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ponytail: the engine's clients live under api/; a shared package would replace this path line.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))

from screener.sources import edinet, jpx  # noqa: E402
from screener.sources.edgar import EdgarClient, NoXbrlDataError, TICKER_MAP_URL, FACTS_URL  # noqa: E402

from .object_store import DATA_ROOT, LocalObjectStore  # noqa: E402

SEC_ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}
SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"
JST = timezone(timedelta(hours=9))


class Index:
    def __init__(self, path: Path = DATA_ROOT / "index.db"):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS source_file (
            url TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
            kind TEXT NOT NULL, company TEXT, accession TEXT, form TEXT, filed TEXT,
            fetched_at TEXT NOT NULL, PRIMARY KEY (url, sha256))""")

    def has(self, url: str) -> bool:
        return self.conn.execute("SELECT 1 FROM source_file WHERE url = ?", (url,)).fetchone() is not None

    def add(self, url, stored, kind, company=None, accession=None, form=None, filed=None):
        self.conn.execute(
            "INSERT OR IGNORE INTO source_file VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (url, stored.content_sha256, stored.byte_size, kind, company, accession, form,
             filed, datetime.now(timezone.utc).isoformat()))
        self.conn.commit()


class Downloader:
    def __init__(self, store: LocalObjectStore, index: Index):
        self.store, self.index = store, index

    def keep(self, url: str, data: bytes, kind: str, **filing) -> bytes:
        self.index.add(url, self.store.put_verified(data, ""), kind, **filing)
        return data

    def sec(self, history: bool, limit: int | None) -> None:
        client = EdgarClient()
        tickers = json.loads(self.keep(TICKER_MAP_URL, client.fetch(TICKER_MAP_URL).data,
                                       "sec_ticker_list"))
        ciks = sorted({f"{int(row['cik_str']):010d}" for row in tickers.values()})[:limit]
        for position, cik in enumerate(ciks, 1):
            try:
                self._sec_company(client, cik, history)
            except Exception as exc:  # one company's failure must not stop the rest
                print(f"SEC {cik}: {exc}")
            if position % 100 == 0:
                print(f"SEC {position}/{len(ciks)} companies")

    def _sec_company(self, client: EdgarClient, cik: str, history: bool) -> None:
        url = SUBMISSIONS_URL.format(name=f"CIK{cik}.json")
        submissions = json.loads(self.keep(url, client.fetch(url).data, "sec_submissions", company=cik))
        pages = [submissions["filings"]["recent"]]
        if history:
            for page in submissions["filings"].get("files") or ():
                url = SUBMISSIONS_URL.format(name=page["name"])
                pages.append(json.loads(self.keep(url, client.fetch(url).data,
                                                  "sec_submissions", company=cik)))
        try:
            url = FACTS_URL.format(cik=cik)
            self.keep(url, client.fetch(url).data, "sec_company_facts", company=cik)
        except NoXbrlDataError:
            pass
        annual = sorted((
            (page["filingDate"][i], page["form"][i], page["accessionNumber"][i], page["primaryDocument"][i])
            for page in pages for i in range(len(page["form"]))
            if page["form"][i] in SEC_ANNUAL_FORMS and page["primaryDocument"][i]
        ), reverse=True)
        for filed, form, accession, document in annual if history else annual[:1]:
            url = ARCHIVE_URL.format(cik=int(cik), accession=accession.replace("-", ""), document=document)
            if not self.index.has(url):
                self.keep(url, client.fetch(url).data, "sec_main_document",
                          company=cik, accession=accession, form=form, filed=filed)

    def edinet(self, history: bool, limit: int | None) -> None:
        client = edinet.EdinetClient()
        if not client.api_key:
            print("EDINET skipped: EDINET_API_KEY is not set")
            return
        workbook = client.http.get(jpx.LIST_URL)
        workbook.raise_for_status()
        listed = jpx.listed_companies(self.keep(jpx.LIST_URL, workbook.content, "jpx_listing"))
        yesterday = datetime.now(JST).date() - timedelta(days=1)
        # EDINET serves ten years of lists; a latest-only run needs a little over one year
        day = yesterday - timedelta(days=3650 if history else 400)
        reports, withdrawn = {}, set()
        while day <= yesterday:
            fetched = client.fetch_documents_on(day.isoformat())
            payload = json.loads(fetched.data)
            if payload.get("metadata", {}).get("status") != "200":
                raise edinet.EdinetError(f"EDINET list unavailable for {day}")
            self.keep(fetched.url, fetched.data, "edinet_daily_list", filed=day.isoformat())
            rows = payload.get("results") or []
            withdrawn |= edinet.withdrawn_documents(rows)
            for row in edinet.annual_filings(rows):
                code = row["secCode"]
                if len(code) == 5 and code.endswith("0") and code[:-1] in listed:
                    reports.setdefault(code[:-1], []).append(row)
            day += timedelta(days=1)
        companies = sorted(reports)[:limit]
        for position, code in enumerate(companies, 1):
            rows = [row for row in reports[code]
                    if row["docID"] not in withdrawn and row.get("parentDocID") not in withdrawn]
            rows.sort(key=lambda row: row["submitDateTime"], reverse=True)
            for row in rows if history else rows[:1]:
                try:
                    self._edinet_report(client, code, row)
                except Exception as exc:  # one report's failure must not stop the rest
                    print(f"EDINET {code} {row['docID']}: {exc}")
            if position % 100 == 0:
                print(f"EDINET {position}/{len(companies)} companies")

    def _edinet_report(self, client, code: str, row: dict) -> None:
        document = row["docID"]
        url = f"{edinet.API_ROOT}/documents/{document}?type=1"
        if self.index.has(url):
            return
        archive = client.fetch_xbrl_archive(document).data
        edinet.validate_xbrl_archive(archive, document)
        self.keep(url, archive, "edinet_archive", company=code, accession=document,
                  form=row["docTypeCode"], filed=row["submitDateTime"][:10])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--history", action="store_true", help="every annual report, not only the latest")
    parser.add_argument("--only", choices=["sec", "edinet"])
    parser.add_argument("--limit", type=int, help="first N companies of each source (a trial run)")
    args = parser.parse_args(argv)
    downloader = Downloader(LocalObjectStore(), Index())
    if args.only in (None, "sec"):
        downloader.sec(args.history, args.limit)
    if args.only in (None, "edinet"):
        downloader.edinet(args.history, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
