"""filings.parquet: one row per filing that raw_facts names, and every stored EDINET report.

    python -m screener.agent_data.filings [--out DIR]

Reads DIR/raw_facts, so build that first. SEC filings take form, filed date,
fiscal year and period, and filer from the quarterly data sets' sub.txt when SEC
listed them there, else from their Company Facts rows (then period_end is empty).
EDINET filings are the reports the last raw_facts build read or left out (its
_manifest.json) and take their details from EDINET's list record: ``amends`` is the
report a correction corrects, and a ``withdrawn`` filing has no raw_facts rows (P-19).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

import pyarrow as pa

from ..sources.edinet import EdinetError, reported_period_end
from ..storage.source_files import open_local
from .raw_facts import _TSV, DEFAULT_OUT, connect, dera_quarters, edinet_archives, extract, sql_text

_SEC_URL = ("'https://www.sec.gov/Archives/edgar/data/' || CAST(f.filer_id AS BIGINT) || '/'"
            " || replace(f.accession, '-', '') || '/' || f.accession || '-index.htm'")


def _sql_list(paths) -> str:
    return "[" + ", ".join(sql_text(path) for path in paths) + "]"


def _edinet_table(files, out) -> pa.Table:
    """The EDINET reports raw_facts read or left out, per its manifest; reports
    stored after that build wait for the next one."""
    path = out / "raw_facts" / "_manifest.json"
    entry = json.loads(path.read_text())["sources"].get("edinet", {}) if path.exists() else {}
    built = {file["id"] for file in entry.get("source_files", ())}
    built.update(document for dropped in entry.get("dropped", ()) for document in dropped["files"])
    rows = []
    for file, record, withdrawn in edinet_archives(files):
        if file.accession not in built:
            continue
        period_end = record.get("periodEnd")
        if not period_end and not withdrawn:  # corrections: only the filing itself says
            try:
                period_end = reported_period_end(files.read(file), file.accession)
            except EdinetError:
                period_end = None
        rows.append({"accession": file.accession, "filer_id": file.company, "form": file.form,
                     "filed": file.filed, "period_start": record.get("periodStart"),
                     "period_end": period_end, "url": file.url,
                     "amends": record.get("parentDocID"), "withdrawn": withdrawn})
    return pa.Table.from_pylist(rows, schema=pa.schema(
        [(name, pa.bool_() if name == "withdrawn" else pa.string()) for name in
         ("accession", "filer_id", "form", "filed", "period_start", "period_end", "url",
          "amends", "withdrawn")]))


def build(out=DEFAULT_OUT, files=None) -> int:
    """Write ``out``/filings.parquet; returns its row count."""
    files = files or open_local()
    work = out / "filings.tmp"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    sec_parts = sorted((out / "raw_facts").glob("source=sec_*/year=*/*.parquet"))
    subs = [extract(files, quarter, ("sub.txt",), work / quarter.accession)[0]
            for quarter in dera_quarters(files)]
    sec = (f"""SELECT accession, any_value(filer_id) AS filer_id, any_value(form) AS form,
                 min(filed) AS filed, any_value(fy) AS fy, any_value(fp) AS fp
               FROM read_parquet({_sql_list(sec_parts)}) GROUP BY accession""" if sec_parts else
           "SELECT NULL::VARCHAR accession, NULL::VARCHAR filer_id, NULL::VARCHAR form,"
           " NULL::DATE filed, NULL::INTEGER fy, NULL::VARCHAR fp WHERE false")
    sub = (f"""SELECT adsh, cik, form, filed, period, fy, fp FROM read_csv({_sql_list(subs)}, {_TSV})
               QUALIFY row_number() OVER (PARTITION BY adsh ORDER BY filed DESC) = 1""" if subs else
           "SELECT NULL::VARCHAR adsh, NULL cik, NULL form, NULL filed, NULL period, NULL fy,"
           " NULL fp WHERE false")
    target = work / "filings.parquet"
    with connect(out) as con:
        edinet = _edinet_table(files, out)
        con.register("edinet", edinet)
        con.execute(f"""COPY (
          WITH f AS ({sec}), s AS ({sub})
          SELECT f.accession, 'sec' AS source, coalesce(lpad(s.cik, 10, '0'), f.filer_id) AS filer_id,
            coalesce(s.form, f.form) AS form,
            coalesce(CAST(strptime(s.filed, '%Y%m%d') AS DATE), f.filed) AS filed,
            NULL::DATE AS period_start, CAST(strptime(s.period, '%Y%m%d') AS DATE) AS period_end,
            coalesce(TRY_CAST(s.fy AS INTEGER), f.fy) AS fy, coalesce(s.fp, f.fp) AS fp,
            {_SEC_URL} AS url, NULL::VARCHAR AS amends, false AS withdrawn
          FROM f LEFT JOIN s ON s.adsh = f.accession
          UNION ALL
          SELECT accession, 'edinet', filer_id, form, CAST(filed AS DATE),
            CAST(period_start AS DATE), CAST(period_end AS DATE), NULL::INTEGER, NULL,
            url, amends, withdrawn
          FROM edinet
          ORDER BY filer_id, filed, accession
        ) TO {sql_text(target)} (FORMAT parquet, COMPRESSION zstd)""")
        count = con.execute(f"SELECT count(*) FROM read_parquet({sql_text(target)})").fetchone()[0]
    os.replace(target, out / "filings.parquet")
    shutil.rmtree(work)
    print(f"filings: {count:,} rows", flush=True)
    return count


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=type(DEFAULT_OUT), default=DEFAULT_OUT)
    build(parser.parse_args(argv).out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
