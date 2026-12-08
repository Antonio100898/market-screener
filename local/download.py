"""Download SEC and EDINET source files into storage.

For every SEC company on SEC's ticker list: its filing list, its Company Facts and
the main document of its annual reports (10-K, 20-F, 40-F and amendments). SEC's
quarterly financial-statement and insider data sets (``--only datasets``). For
every TSE-listed company: its EDINET annual report archives. Past exchange rates
(``--only fx``): the Federal Reserve's H.10 daily rates since 1971, and Yahoo's daily
history of each currency H.10 does not cover that the stored companies use. Without ``--history``
only each company's latest annual report is downloaded; with it, every one.

The engine's own clients do the downloading and store every file through
``screener.storage.source_files`` (compressed, by checksum, under ``local/data``), so a
file is downloaded the same way here and in the engine. A filing already stored
is not downloaded again; lists and Company Facts are stored again when changed.

Run from the repo root:
    backend/.venv/bin/python -m local.download [--history] [--only sec|datasets|edinet|fx] [--limit N]
EDINET needs EDINET_API_KEY in the environment; without it EDINET is skipped.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ponytail: the engine lives under backend/; installing it as a package would replace this line.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from screener.storage.source_files import SourceFiles, open_local  # noqa: E402
from screener.engine import store  # noqa: E402
from screener.sources import dera, edinet, fx_rates, insiders, jpx  # noqa: E402
from screener.sources.edgar import EdgarClient, NoXbrlDataError  # noqa: E402

SEC_ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
JST = timezone(timedelta(hours=9))


def sec(files: SourceFiles, history: bool, limit: int | None) -> None:
    client = EdgarClient(files=files)
    ciks = sorted({f"{int(row['cik_str']):010d}" for row in client.ticker_list().values()})[:limit]
    for position, cik in enumerate(ciks, 1):
        try:
            _sec_company(client, cik, history)
        except Exception as exc:  # one company's failure must not stop the rest
            print(f"SEC {cik}: {exc}", flush=True)
        if position % 100 == 0:
            print(f"SEC {position}/{len(ciks)} companies", flush=True)


def _sec_company(client: EdgarClient, cik: str, history: bool) -> None:
    submissions = client.submissions(cik)
    pages = [submissions["filings"]["recent"]]
    if history:
        for page in submissions["filings"].get("files") or ():
            url = SUBMISSIONS_PAGE_URL.format(name=page["name"])
            data = client.fetch(url).data
            client.files.put(data, url=url, kind="sec_submissions", company=cik)
            pages.append(json.loads(data))
    try:
        client.company_facts(cik)
    except NoXbrlDataError:
        pass
    annual = sorted((
        (page["filingDate"][i], page["form"][i], page["accessionNumber"][i], page["primaryDocument"][i])
        for page in pages for i in range(len(page["form"]))
        if page["form"][i] in SEC_ANNUAL_FORMS and page["primaryDocument"][i]
    ), reverse=True)
    for filed, form, accession, document in annual if history else annual[:1]:
        try:
            client.main_document(cik, accession, document, form=form, filed=filed)
        except Exception as exc:  # one missing document must not stop the company's others
            print(f"SEC {cik} {accession}: {exc}", flush=True)


def datasets(files: SourceFiles) -> None:
    """SEC's quarterly data sets: financial statements (dimensioned facts) since
    2009 and insider transactions since 2016. A published quarter never changes."""
    client = EdgarClient(files=files)
    today = datetime.now(timezone.utc).date()
    for quarter in dera.quarters_through(dera.Quarter(2009, 1), dera.latest_published(today)):
        try:
            found = dera.download(quarter, client)
            print(f"SEC data set {quarter}: {'stored' if found else 'not published yet'}", flush=True)
        except Exception as exc:  # one quarter's failure must not stop the rest
            print(f"SEC data set {quarter}: {exc}", flush=True)
    for quarter, url in sorted(insiders.quarter_urls(client.user_agent).items()):
        try:
            insiders.download(quarter, url, client)
            print(f"SEC insider data set {quarter}: stored", flush=True)
        except Exception as exc:
            print(f"SEC insider data set {quarter}: {exc}", flush=True)


def japan(files: SourceFiles, history: bool, limit: int | None) -> None:
    client = edinet.EdinetClient(files=files)
    if not client.api_key:
        print("EDINET skipped: EDINET_API_KEY is not set")
        return
    workbook = client.http.get(jpx.LIST_URL)
    workbook.raise_for_status()
    files.put(workbook.content, url=jpx.LIST_URL, kind="jpx_listing")
    listed = jpx.listed_companies(workbook.content)
    yesterday = datetime.now(JST).date() - timedelta(days=1)
    # EDINET serves ten years of lists; a latest-only run needs a little over one year
    start = yesterday - timedelta(days=3650 if history else 400)
    records, _, _ = edinet.annual_index(client, start, yesterday)
    reports: dict[str, list[dict]] = {}
    for record in records:
        code = record["secCode"]
        if len(code) == 5 and code.endswith("0") and code[:-1] in listed:
            reports.setdefault(code[:-1], []).append(record)
    companies = sorted(reports)[:limit]
    for position, code in enumerate(companies, 1):
        newest_first = sorted(reports[code], key=lambda record: record["submitDateTime"], reverse=True)
        for record in newest_first if history else newest_first[:1]:
            _edinet_archive(client, code, record)
        if position % 100 == 0:
            print(f"EDINET {position}/{len(companies)} companies", flush=True)


EDINET_RETRY_WAITS = (30, 60, 120, 240, 480, 900, 900, 900)  # seconds; about an hour in all


def _edinet_archive(client, code: str, record: dict) -> None:
    """Store one report. A lost connection or a server error is waited out and
    retried, so an outage does not skip thousands of reports; a report EDINET
    answers without (missing, not an archive) is reported and skipped."""
    for wait in (*EDINET_RETRY_WAITS, None):
        try:
            client.xbrl_archive(record)
            return
        except edinet.EdinetHttpError as exc:
            transient = exc.status_code == 429 or exc.status_code >= 500
            error = exc
        except edinet.EdinetError as exc:
            transient = "request failed" in str(exc)
            error = exc
        except Exception as exc:  # one report's failure must not stop the rest
            transient, error = False, exc
        if not transient or wait is None:
            print(f"EDINET {code} {record['docID']}: {error}", flush=True)
            return
        print(f"EDINET {code} {record['docID']}: {error}; retry in {wait}s", flush=True)
        time.sleep(wait)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--history", action="store_true", help="every annual report, not only the latest")
    parser.add_argument("--only", choices=["sec", "datasets", "edinet", "fx"])
    parser.add_argument("--limit", type=int, help="first N companies of each source (a trial run)")
    args = parser.parse_args(argv)
    files = open_local()
    if args.only in (None, "sec"):
        sec(files, args.history, args.limit)
    if args.only in (None, "datasets"):
        datasets(files)
    if args.only in (None, "edinet"):
        japan(files, args.history, args.limit)
    if args.only in (None, "fx"):
        fx_rates.download(files, store.market_currencies(store.connect()),
                          log=lambda line: print(line, flush=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
