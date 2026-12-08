import io
import json
import zipfile
from datetime import date
from decimal import Decimal

import duckdb
import pytest

from helpers import source_files, store_company_facts

from screener.agent_data import filings, raw_facts
from screener.sources.dera import _period
from screener.sources.edinet import xbrl_facts


def rows(out, source):
    con = duckdb.connect()
    files = raw_facts.sql_text(out / "raw_facts" / f"source={source}" / "**" / "*.parquet")
    result = con.execute(f"""SELECT * FROM read_parquet({files},
        hive_partitioning=1, filename=1) ORDER BY filename""")
    names = [column[0] for column in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


def fact(val, accn, filed, end, start=None, **extra):
    out = {"val": val, "accn": accn, "filed": filed, "end": end, "form": "10-K", "fy": 2017,
           "fp": "FY", **extra}
    if start:
        out["start"] = start
    return out


def companyfacts(revenue):
    return {"cik": 320193, "facts": {"us-gaap": {
        "Revenue": {"units": {"USD": revenue}},
        "EarningsPerShareDiluted": {"units": {"USD/shares": [
            fact(9.21, "0000320193-17-000070", "2017-11-03", "2017-09-30", "2016-09-25")]}}}}}


def test_companyfacts_reads_newest_file_exactly_and_rebuild_drops_stale_years(tmp_path):
    files = source_files()
    store_company_facts(files, "0000320193", companyfacts(
        [fact(1, "old", "2015-01-01", "2014-12-31")]))
    raw_facts.build(tmp_path, ["sec_companyfacts"], files=files, workers=1)
    assert {r["year"] for r in rows(tmp_path, "sec_companyfacts")} == {2015, 2017}

    store_company_facts(files, "0000320193", companyfacts([
        fact(229234000000, "0000320193-19-000119", "2019-10-31", "2017-09-30", "2016-09-25",
             frame="CY2017")]))
    assert raw_facts.build(tmp_path, ["sec_companyfacts"], files=files, workers=1) == {
        "sec_companyfacts": 2}
    found = rows(tmp_path, "sec_companyfacts")
    assert {r["year"] for r in found} == {2017, 2019}  # the 2015 partition is gone
    revenue = next(r for r in found if r["concept"] == "Revenue")
    assert revenue["value"] == Decimal("229234000000")
    assert (revenue["filer_id"], revenue["accession"], revenue["filed"], revenue["form"]) == (
        "0000320193", "0000320193-19-000119", date(2019, 10, 31), "10-K")
    assert (revenue["period_start"], revenue["period_end"], revenue["frame"]) == (
        date(2016, 9, 25), date(2017, 9, 30), "CY2017")
    assert revenue["source_locator"] == "facts/us-gaap/Revenue/units/USD/0"
    assert revenue["dimensions"] == [] and revenue["is_extension"] is False
    eps = next(r for r in found if r["concept"] == "EarningsPerShareDiluted")
    assert eps["value"] == Decimal("9.21") and eps["unit"] == "USD/shares"
    assert not (tmp_path / "raw_facts.tmp").exists() and not (tmp_path / "raw_facts.old").exists()


def test_value_that_decimal_cannot_hold_exactly_stops_the_build(tmp_path):
    files = source_files()
    store_company_facts(files, "0000000001", companyfacts(
        [fact(0.12345678901, "a", "2020-01-01", "2019-12-31")]))
    with pytest.raises(duckdb.Error, match="not exact"):
        raw_facts.build(tmp_path, ["sec_companyfacts"], files=files, workers=1)
    assert not (tmp_path / "raw_facts" / "source=sec_companyfacts").exists()


def dera_zip(sub, num):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as bundle:
        bundle.writestr("sub.txt", "\n".join("\t".join(row) for row in sub) + "\n")
        bundle.writestr("num.txt", "\n".join("\t".join(row) for row in num) + "\n")
    return data.getvalue()


def manifest(out):
    return json.loads((out / "raw_facts" / "_manifest.json").read_text())["sources"]


def test_sample_build_refuses_the_default_folder():
    with pytest.raises(ValueError, match="--out"):
        raw_facts.build(raw_facts.DEFAULT_OUT, ["edinet"], limit=1, files=source_files())


def test_datasets_rebuild_periods_dimensions_and_skip_rows_without_a_filing(tmp_path):
    tmp_path = tmp_path / "o'quote"  # paths enter SQL as quoted literals
    files = source_files()
    sub = [("adsh", "cik", "form", "period", "fy", "fp", "filed"),
           ("0000320193-24-000123", "320193", "10-K", "20240930", "2024", "FY", "20241101")]
    num = [("adsh", "tag", "version", "ddate", "qtrs", "uom", "segments", "coreg", "value", "footnote"),
           ("0000320193-24-000123", "RevenueFromContractWithCustomerExcludingAssessedTax",
            "us-gaap/2024", "20240930", "4", "USD", "ProductOrServiceAxis=IPhoneMember;", "",
            "201183000000.0000", ""),
           ("0000320193-24-000123", "Custom", "0000320193-24-000123", "20240930", "0", "USD",
            "", "Sub Co", "", ""),
           ("0000320193-24-000123", "Quoted", "us-gaap/2024", "20240930", "0", "USD",
            '"InvestmentIdentifier=Loan\tL + 6.25%;"', "", "5", ""),
           ("0000000000-24-000001", "Orphan", "us-gaap/2024", "20240930", "0", "USD", "", "", "1", "")]
    files.put(dera_zip(sub, num), url="https://sec/2024q4.zip", kind="sec_dera_quarter",
              accession="2024q4")
    assert raw_facts.build(tmp_path, ["sec_datasets"], files=files) == {"sec_datasets": 3}
    custom, quoted, revenue = sorted(rows(tmp_path, "sec_datasets"), key=lambda r: r["concept"])
    assert revenue["value"] == Decimal("201183000000")
    assert (revenue["taxonomy"], revenue["taxonomy_version"], revenue["is_extension"]) == (
        "us-gaap", "2024", False)
    start, end = _period("20240930", "4")
    assert (revenue["period_start"].isoformat(), revenue["period_end"].isoformat()) == (start, end)
    assert revenue["qtrs"] == 4 and revenue["period_rounded"] is True
    assert revenue["dimensions"] == [{"axis": "ProductOrServiceAxis", "member": "IPhoneMember"}]
    assert (revenue["filer_id"], revenue["form"], revenue["filed"], revenue["fy"], revenue["year"]) == (
        "0000320193", "10-K", date(2024, 11, 1), 2024, 2024)
    assert (custom["taxonomy"], custom["is_extension"], custom["coreg"]) == ("ext", True, "Sub Co")
    assert custom["value"] is None and custom["period_start"] is None
    recorded = manifest(tmp_path)["sec_datasets"]
    assert recorded["rows"] == 3 and recorded["source_files"][0]["id"] == "2024q4"
    assert recorded["dropped"] == [{"reason": "filing missing from SEC's sub.txt of 2024q4",
                                    "files": ["0000000000-24-000001"], "rows": 1}]
    assert quoted["dimensions"] == [{"axis": "InvestmentIdentifier", "member": "Loan\tL + 6.25%"}]


XBRL = """<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
    xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xmlns:jpcrp_cor="http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/2024-11-01/jpcrp_cor"
    xmlns:ext="http://disclosure.edinet-fsa.go.jp/jpcrp030000/asr/001/E33858-000/2021-12-31/01/2022-03-27">
  <xbrli:context id="Prior4YearDuration_NonConsolidatedMember">
    <xbrli:entity><xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E33858-000</xbrli:identifier>
      <xbrli:segment><xbrldi:explicitMember dimension="jpcrp_cor:ConsolidatedOrNonConsolidatedAxis">jpcrp_cor:NonConsolidatedMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:startDate>2021-01-01</xbrli:startDate><xbrli:endDate>2021-12-31</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:unit id="JPY"><xbrli:measure>iso4217:JPY</xbrli:measure></xbrli:unit>
  <jpcrp_cor:NetSalesSummaryOfBusinessResults contextRef="Prior4YearDuration_NonConsolidatedMember"
    unitRef="JPY" decimals="-3">{value}</jpcrp_cor:NetSalesSummaryOfBusinessResults>
  <ext:Nothing contextRef="Prior4YearDuration_NonConsolidatedMember" unitRef="JPY" xsi:nil="true"/>
  <jpcrp_cor:Text contextRef="Prior4YearDuration_NonConsolidatedMember">words</jpcrp_cor:Text>
</xbrli:xbrl>"""


def edinet_archive(value):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as bundle:
        bundle.writestr("XBRL/PublicDoc/report.xbrl", XBRL.format(value=value))
    return data.getvalue()


def test_xbrl_facts_keeps_nil_and_decimals_only_when_asked():
    archive = edinet_archive("893603000")
    assert [f["tag"] for f in xbrl_facts(archive, "S100XUPT")] == ["NetSalesSummaryOfBusinessResults"]
    kept = xbrl_facts(archive, "S100XUPT", keep_nil=True)
    assert [(f["tag"], f["value"], f["nil"], f["decimals"]) for f in kept] == [
        ("NetSalesSummaryOfBusinessResults", Decimal("893603000"), False, "-3"),
        ("Nothing", None, True, None)]


def put_edinet(files, document, value, filed, form="120", parent=None, status="0"):
    record = {"docID": document, "edinetCode": "E33858", "docTypeCode": form,
              "parentDocID": parent, "withdrawalStatus": status, "submitDateTime": f"{filed} 09:00",
              "periodStart": None if parent else "2025-01-01",
              "periodEnd": None if parent else "2025-12-31"}
    files.put(edinet_archive(value), url=f"https://edinet/{document}", kind="edinet_archive",
              company="E33858", accession=document, form=form, filed=filed, metadata=record)


def test_edinet_keeps_corrections_as_filed_and_drops_withdrawn_reports(tmp_path):
    tmp_path = tmp_path / "o'quote"
    files = source_files()
    put_edinet(files, "S100XUPT", "893603000", "2025-03-27")
    put_edinet(files, "S100CORR", "900000000", "2025-05-01", form="130", parent="S100XUPT")
    put_edinet(files, "S100GONE", "1", "2025-04-01")
    files.put(b"{}", url="https://edinet/list", kind="edinet_daily_list", filed="2025-04-02",
              metadata={"withdrawn": ["S100GONE"]})
    assert raw_facts.build(tmp_path, ["edinet"], files=files, workers=1) == {"edinet": 4}
    found = rows(tmp_path, "edinet")
    assert {r["accession"] for r in found} == {"S100XUPT", "S100CORR"}
    sales = next(r for r in found if r["accession"] == "S100XUPT" and not r["is_nil"])
    assert (sales["concept"], sales["value"], sales["unit"], sales["decimals"]) == (
        "NetSalesSummaryOfBusinessResults", Decimal("893603000"), "JPY", "-3")
    assert (sales["period_start"], sales["period_end"]) == (date(2021, 1, 1), date(2021, 12, 31))
    assert sales["dimensions"] == [
        {"axis": "ConsolidatedOrNonConsolidatedAxis", "member": "NonConsolidatedMember"}]
    assert (sales["taxonomy"], sales["taxonomy_version"], sales["is_extension"]) == (
        "jpcrp_cor", "2024-11-01", False)
    assert sales["source_locator"] == "XBRL/PublicDoc/report.xbrl#2"
    correction = next(r for r in found if r["accession"] == "S100CORR" and not r["is_nil"])
    assert (correction["value"], correction["filed"], correction["form"]) == (
        Decimal("900000000"), date(2025, 5, 1), "130")
    nil = next(r for r in found if r["is_nil"])
    assert (nil["value"], nil["taxonomy"], nil["is_extension"]) == (None, "ext", True)

    assert [d["files"] for d in manifest(tmp_path)["edinet"]["dropped"]] == [["S100GONE"]]

    put_edinet(files, "S100LATE", "1", "2025-06-01")  # stored after the build: next build
    assert filings.build(tmp_path, files=files) == 3
    con = duckdb.connect()
    listed = {row[0]: row[1:] for row in con.execute(
        "SELECT accession, amends, withdrawn, period_end, filed FROM read_parquet(?)",
        [str(tmp_path / "filings.parquet")]
    ).fetchall()}
    assert listed["S100GONE"][1] is True
    assert listed["S100CORR"][:2] == ("S100XUPT", False)
    assert listed["S100XUPT"] == (None, False, date(2025, 12, 31), date(2025, 3, 27))


def test_sec_filings_prefer_the_data_set_listing(tmp_path):
    files = source_files()
    store_company_facts(files, "0000320193", companyfacts(
        [fact(1, "0000320193-24-000123", "2024-11-01", "2024-09-30")]))
    sub = [("adsh", "cik", "form", "period", "fy", "fp", "filed"),
           ("0000320193-24-000123", "320193", "10-K", "20240928", "2024", "FY", "20241101")]
    num = [("adsh", "tag", "version", "ddate", "qtrs", "uom", "segments", "coreg", "value", "footnote")]
    files.put(dera_zip(sub, num), url="https://sec/2024q4.zip", kind="sec_dera_quarter",
              accession="2024q4")
    raw_facts.build(tmp_path, ["sec_companyfacts"], files=files, workers=1)
    assert filings.build(tmp_path, files=files) == 2
    con = duckdb.connect()
    found = dict((row[0], row[1:]) for row in con.execute(
        f"SELECT accession, source, form, period_end, fy, url FROM '{tmp_path}/filings.parquet'"
    ).fetchall())
    assert found["0000320193-24-000123"] == (
        "sec", "10-K", date(2024, 9, 28), 2024,
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/"
        "0000320193-24-000123-index.htm")


def test_the_guide_documents_exactly_the_built_columns(tmp_path):
    from screener.agent_data.guide import FILINGS, RAW_FACTS
    files = source_files()
    store_company_facts(files, "0000320193", companyfacts(
        [fact(1, "0000320193-24-000123", "2024-11-01", "2024-09-30")]))
    raw_facts.build(tmp_path, ["sec_companyfacts"], files=files, workers=1)
    filings.build(tmp_path, files=files)
    con = duckdb.connect()
    built = lambda path, hive: [c[0] for c in con.execute(
        f"DESCRIBE SELECT * FROM read_parquet({raw_facts.sql_text(path)}, hive_partitioning={hive})").fetchall()]
    assert sorted(built(tmp_path / "raw_facts" / "**" / "*.parquet", 1)) == sorted(c[0] for c in RAW_FACTS)
    assert sorted(built(tmp_path / "filings.parquet", 0)) == sorted(c[0] for c in FILINGS)
