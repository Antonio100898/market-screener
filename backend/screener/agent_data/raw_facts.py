"""raw_facts: every numeric fact as the company filed it, from the stored source files.

    python -m screener.agent_data.raw_facts [--out DIR] [--source S ...] [--limit N] [--workers N]

Writes DIR/raw_facts/source=<source>/year=<filed year>/part-*.parquet, one long
table, not normalized: tags, units, periods and values stay as filed, with no
currency conversion and no deduplication across sources. Each file is zstd and
sorted by concept, filer_id, period_end. Sources:

- sec_companyfacts: the newest stored SEC Company Facts file of each company.
- sec_datasets: every stored SEC quarterly Financial Statement Data Set (num.txt).
  Period ends are rounded to month end by SEC (``period_rounded``); the start is
  rebuilt from the number of quarters.
- edinet: every stored EDINET annual report and correction, except withdrawn ones
  (see ``edinet_archives``). Numeric facts only, nil facts included.

A source is built in DIR/raw_facts.tmp, then renamed into place, replacing that
source's previous build. Only parsed rows are held in memory, one file at a time.
DIR/raw_facts/_manifest.json records, per source, the rows written, when, the
source files read (id and SHA-256), and every row or file left out with its reason.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
import time
import zipfile
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import partial
from multiprocessing import Pool
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from ..sources.edinet import EdinetError, withdrawn_documents, xbrl_facts
from ..storage.source_files import DEFAULT_ROOT, SourceFile, open_local

SOURCES = ("sec_companyfacts", "sec_datasets", "edinet")
DEFAULT_OUT = DEFAULT_ROOT / "parquet"
DERA_KIND = "sec_dera_quarter"

DIMENSION = pa.struct([("axis", pa.string()), ("member", pa.string())])
# Every column as text except flags and dimensions; types are set once, in _FINAL.
SPILL = pa.schema([
    ("source", pa.string()), ("filer_id", pa.string()), ("accession", pa.string()),
    ("form", pa.string()), ("filed", pa.string()), ("fy", pa.string()), ("fp", pa.string()),
    ("taxonomy", pa.string()), ("taxonomy_version", pa.string()), ("concept", pa.string()),
    ("is_extension", pa.bool_()), ("period_start", pa.string()), ("period_end", pa.string()),
    ("period_rounded", pa.bool_()), ("qtrs", pa.string()), ("unit", pa.string()),
    ("value", pa.string()), ("decimals", pa.string()), ("is_nil", pa.bool_()),
    ("dimensions", pa.list_(DIMENSION)), ("coreg", pa.string()), ("frame", pa.string()),
    ("source_sha256", pa.string()), ("source_locator", pa.string()),
])

# A value that DECIMAL(38,10) cannot hold exactly stops the build by name; it is never rounded.
_FINAL = r"""COPY (SELECT * REPLACE (
    CAST(filed AS DATE) AS filed, CAST(fy AS INTEGER) AS fy,
    CAST(period_start AS DATE) AS period_start, CAST(period_end AS DATE) AS period_end,
    CAST(qtrs AS INTEGER) AS qtrs,
    CASE WHEN value IS NULL OR regexp_full_match(value, '-?\d{{1,28}}(\.\d{{1,10}})?')
         THEN CAST(value AS DECIMAL(38, 10))
         ELSE error('raw_facts: value not exact in DECIMAL(38,10): ' || accession || ' ' || value)
    END AS value)
  FROM ({relation}) ORDER BY concept, filer_id, period_end)
TO {path} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 250000)"""

# Since 2022 SEC quotes fields that hold tabs (segments of fund holdings).
_TSV = """delim='\t', quote='"', escape='"', header=true, all_varchar=true"""
_DERA = """SELECT 'sec_datasets' AS source, lpad(s.cik, 10, '0') AS filer_id, n.adsh AS accession,
  s.form, strftime(strptime(s.filed, '%Y%m%d'), '%Y-%m-%d') AS filed, s.fy, s.fp,
  CASE WHEN contains(n.version, '/') THEN split_part(n.version, '/', 1) ELSE 'ext' END AS taxonomy,
  CASE WHEN contains(n.version, '/') THEN split_part(n.version, '/', 2) ELSE n.version END
    AS taxonomy_version,
  n.tag AS concept, NOT contains(n.version, '/') AS is_extension,
  CASE WHEN n.qtrs <> '0' THEN strftime(date_trunc('month', strptime(n.ddate, '%Y%m%d'))
    - to_months(CAST(n.qtrs AS INTEGER) * 3 - 1), '%Y-%m-%d') END AS period_start,
  strftime(strptime(n.ddate, '%Y%m%d'), '%Y-%m-%d') AS period_end,
  true AS period_rounded, n.qtrs, n.uom AS unit, n.value, NULL::VARCHAR AS decimals,
  NULL::BOOLEAN AS is_nil,
  [{{'axis': split_part(x, '=', 1), 'member': substr(x, strpos(x, '=') + 1)}}
   FOR x IN string_split(coalesce(n.segments, ''), ';') IF x <> ''] AS dimensions,
  n.coreg, NULL::VARCHAR AS frame, {sha} AS source_sha256, {locator} AS source_locator
FROM read_csv({num}, {tsv}) n JOIN read_csv({sub}, {tsv}) s USING (adsh)
WHERE left(s.filed, 4) = {year}"""

_STANDARD_NAMESPACE = re.compile(r"/(\d{4}-\d{2}-\d{2})/([A-Za-z][\w-]*)/?$")
_PREFIX = re.compile(r"^[A-Za-z_][\w.-]*:(?=\S)")

_files = None


def sql_text(value) -> str:
    """``value`` as a quoted SQL string literal (paths and stored names go into SQL this way)."""
    return "'" + str(value).replace("'", "''") + "'"


def _year(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}", value):
        raise ValueError(f"raw_facts: filed year is not four digits: {value!r}")
    return value


def _store():
    """This process's handle on the stored files (each worker opens its own)."""
    global _files
    if _files is None:
        _files = open_local()
    return _files


def companyfacts_rows(file: SourceFile) -> tuple[list[dict], dict | None]:
    """Every fact of one Company Facts file; numbers keep their JSON text."""
    doc = json.loads(_store().read(file), parse_float=str, parse_int=str)
    rows = []
    for taxonomy, concepts in (doc.get("facts") or {}).items():
        for concept, body in concepts.items():
            for unit, entries in (body.get("units") or {}).items():
                for i, fact in enumerate(entries):
                    rows.append({
                        "source": "sec_companyfacts", "filer_id": file.company,
                        "accession": fact["accn"], "form": fact.get("form"),
                        "filed": fact["filed"], "fy": fact.get("fy"), "fp": fact.get("fp"),
                        "taxonomy": taxonomy, "concept": concept, "is_extension": False,
                        "period_start": fact.get("start"), "period_end": fact.get("end"),
                        "period_rounded": False, "unit": unit, "value": fact["val"],
                        "is_nil": False, "dimensions": [], "frame": fact.get("frame"),
                        "source_sha256": file.sha256,
                        "source_locator": f"facts/{taxonomy}/{concept}/units/{unit}/{i}",
                    })
    return rows, None


def _taxonomy(namespace: str) -> tuple[str, str, bool]:
    """(taxonomy, version, is_extension) of an EDINET namespace URI."""
    standard = _STANDARD_NAMESPACE.search(namespace)
    if standard and "/taxonomy/" in namespace:
        return standard[2], standard[1], False
    return "ext", namespace, True


def edinet_rows(file: SourceFile) -> tuple[list[dict], dict | None]:
    """Every numeric fact of one EDINET archive, nil facts included."""
    try:
        facts = xbrl_facts(_store().read(file), file.accession, keep_nil=True)
    except EdinetError as exc:
        return [], {"reason": f"unreadable archive: {exc}", "files": [file.accession], "rows": None}
    rows = []
    for fact in facts:
        if fact["value"] is None and not fact["nil"]:
            continue  # unreadable text that is not nil: no number was filed
        taxonomy, version, extension = _taxonomy(fact["namespace"])
        rows.append({
            "source": "edinet", "filer_id": file.company, "accession": file.accession,
            "form": file.form, "filed": file.filed, "taxonomy": taxonomy,
            "taxonomy_version": version, "concept": fact["tag"], "is_extension": extension,
            "period_start": fact["start"], "period_end": fact["end"], "period_rounded": False,
            "unit": fact["unit"],
            "value": None if fact["value"] is None else format(fact["value"], "f"),
            "decimals": fact["decimals"], "is_nil": fact["nil"],
            "dimensions": [{"axis": _PREFIX.sub("", d["axis"] or ""),
                            "member": _PREFIX.sub("", d["member"] or "")}
                           for d in fact["dimensions"]],
            "source_sha256": file.sha256,
            "source_locator": f"{fact['source_file']}#{fact['element_ordinal']}",
        })
    return rows, None


def _spill_one(parse, spill: Path, task) -> tuple[int, dict | None]:
    """Parse one file in a worker and write its rows, unsorted, to the spill folder."""
    number, file = task
    rows, problem = parse(file)
    if rows:
        pq.write_table(pa.Table.from_pylist(rows, schema=SPILL), spill / f"{number}.parquet",
                       compression="lz4")
    return len(rows), problem


def _spilled(tasks, parse, tmp: Path, con, workers: int) -> tuple[int, list[dict]]:
    """Parse files in workers into unsorted spill files, then write one sorted file
    per filed year. Returns the rows written and the files dropped, with reasons."""
    spill = tmp / "spill"
    spill.mkdir()
    work = partial(_spill_one, parse, spill)
    started, problems, total = time.time(), [], 0
    with Pool(workers) if workers > 1 else nullcontext() as pool:
        results = pool.imap_unordered(work, enumerate(tasks)) if pool else map(work, enumerate(tasks))
        for done, (count, problem) in enumerate(results, 1):
            total += count
            if problem:
                problems.append(problem)
            if done % 500 == 0:
                print(f"  {done}/{len(tasks)} files, {total:,} rows, "
                      f"{time.time() - started:.0f}s", flush=True)
    for problem in problems:
        print(f"  skipped {problem['files'][0]}: {problem['reason']}", flush=True)
    if total:
        spilled = f"read_parquet({sql_text(spill / '*.parquet')})"
        years = [_year(row[0]) for row in
                 con.execute(f"SELECT DISTINCT left(filed, 4) FROM {spilled}").fetchall()]
        for year in sorted(years):
            (tmp / f"year={year}").mkdir()
            con.execute(_FINAL.format(
                relation=f"SELECT * FROM {spilled} WHERE left(filed, 4) = {sql_text(year)}",
                path=sql_text(tmp / f"year={year}" / "part-0.parquet")))
    shutil.rmtree(spill)
    return total, problems


def _companyfacts(files, tmp, con, limit, workers):
    newest = {}
    for file in files.all("sec_company_facts"):  # newest first
        newest.setdefault(file.company, file)
    tasks = [newest[company] for company in sorted(newest)][:limit]
    return (tasks, *_spilled(tasks, companyfacts_rows, tmp, con, workers))


def edinet_archives(files) -> list[tuple[SourceFile, dict, bool]]:
    """The newest stored archive of each EDINET document, its EDINET list record,
    and whether it is withdrawn: EDINET lists it, or the report it corrects, as
    withdrawn in any stored daily list or in its own record (P-19)."""
    newest = {}
    for file in files.all("edinet_archive"):  # newest first
        newest.setdefault(file.accession, file)
    records = {document: json.loads(file.metadata or "{}") for document, file in newest.items()}
    withdrawn = withdrawn_documents(records.values())
    for daily in files.all("edinet_daily_list"):
        withdrawn.update(json.loads(daily.metadata or "{}").get("withdrawn") or ())
    return [(newest[document], record,
             document in withdrawn or record.get("parentDocID") in withdrawn)
            for document, record in sorted(records.items())]


def _edinet(files, tmp, con, limit, workers):
    archives = edinet_archives(files)
    tasks = [file for file, _, withdrawn in archives if not withdrawn][:limit]
    total, dropped = _spilled(tasks, edinet_rows, tmp, con, workers)
    withdrawn = [file.accession for file, _, gone in archives if gone]
    if withdrawn:
        dropped.append({"reason": "withdrawn, or corrects a withdrawn report (P-19)",
                        "files": withdrawn, "rows": None})
    return tasks, total, dropped


def dera_quarters(files) -> list[SourceFile]:
    """The newest stored file of each quarterly data set, oldest quarter first."""
    newest = {}
    for file in files.all(DERA_KIND):
        newest.setdefault(file.accession, file)
    return [newest[quarter] for quarter in sorted(newest)]


def extract(files, file: SourceFile, members, into: Path) -> list[Path]:
    with zipfile.ZipFile(io.BytesIO(files.read(file))) as bundle:
        return [Path(bundle.extract(member, into)) for member in members]


def _datasets(files, tmp, con, limit, workers):
    tasks, total, dropped = dera_quarters(files)[:limit], 0, []
    for file in tasks:
        work = tmp / "extract"
        num, sub = (sql_text(path) for path in extract(files, file, ("num.txt", "sub.txt"), work))
        filed = con.execute(f"SELECT count(*) FROM read_csv({num}, {_TSV})").fetchone()[0]
        years = [_year(row[0]) for row in con.execute(
            f"SELECT DISTINCT left(filed, 4) FROM read_csv({sub}, {_TSV})").fetchall()]
        written = 0
        for year in sorted(years):
            relation = _DERA.format(num=num, sub=sub, tsv=_TSV, year=sql_text(year),
                                    sha=sql_text(file.sha256),
                                    locator=sql_text(f"{file.accession}.zip/num.txt"))
            path = tmp / f"year={year}" / f"part-{file.accession}.parquet"
            path.parent.mkdir(exist_ok=True)
            con.execute(_FINAL.format(relation=relation, path=sql_text(path)))
            written += pq.ParquetFile(path).metadata.num_rows
        if written != filed:
            orphans = [row[0] for row in con.execute(
                f"SELECT DISTINCT n.adsh FROM read_csv({num}, {_TSV}) n"
                f" ANTI JOIN read_csv({sub}, {_TSV}) s ON s.adsh = n.adsh ORDER BY 1").fetchall()]
            dropped.append({"reason": f"filing missing from SEC's sub.txt of {file.accession}",
                            "files": orphans, "rows": filed - written})
        print(f"  {file.accession}: {written:,} of {filed:,} rows", flush=True)
        total += written
        shutil.rmtree(work)
    return tasks, total, dropped


_BUILDERS = {"sec_companyfacts": _companyfacts, "sec_datasets": _datasets, "edinet": _edinet}


def _replace(new: Path, final: Path) -> None:
    old = final.parents[1] / "raw_facts.old" / final.name
    shutil.rmtree(old, ignore_errors=True)
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        old.parent.mkdir(parents=True, exist_ok=True)
        final.rename(old)
    new.rename(final)
    shutil.rmtree(old.parent, ignore_errors=True)


def connect(out: Path):
    return duckdb.connect(config={"memory_limit": "4GB", "threads": 4,
                                  "temp_directory": str(out / ".duckdb-tmp")})


def _record(out: Path, source: str, entry: dict) -> None:
    """Update this source's entry in raw_facts/_manifest.json."""
    path = out / "raw_facts" / "_manifest.json"
    manifest = json.loads(path.read_text()) if path.exists() else {"sources": {}}
    manifest["sources"][source] = entry
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    os.replace(tmp, path)


def build(out: Path = DEFAULT_OUT, sources=SOURCES, limit: int | None = None,
          workers: int = 6, files=None) -> dict[str, int]:
    """Rebuild each source's raw_facts folder under ``out``; returns rows per source.
    A sample (``limit``) never replaces the full build in the default folder."""
    out = Path(out)
    if limit is not None and out.resolve() == DEFAULT_OUT.resolve():
        raise ValueError(f"a --limit sample build needs its own --out, not {DEFAULT_OUT}")
    global _files
    files = _files = files or open_local()
    counts = {}
    for source in sources:
        started, built_at = time.time(), datetime.now(timezone.utc).isoformat(timespec="seconds")
        tmp = out / "raw_facts.tmp" / f"source={source}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        with connect(out) as con:
            read, counts[source], dropped = _BUILDERS[source](files, tmp, con, limit, workers)
        _replace(tmp, out / "raw_facts" / f"source={source}")
        _record(out, source, {
            "rows": counts[source], "built_at": built_at,
            "seconds": round(time.time() - started), "limit": limit, "dropped": dropped,
            "source_files": [{"id": file.accession or file.company, "sha256": file.sha256}
                             for file in read]})
        print(f"{source}: {counts[source]:,} rows in {time.time() - started:.0f}s", flush=True)
    shutil.rmtree(out / "raw_facts.tmp", ignore_errors=True)
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--source", nargs="+", choices=SOURCES, default=list(SOURCES))
    parser.add_argument("--limit", type=int, help="files per source, for a sample build")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args(argv)
    build(args.out, args.source, args.limit, args.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
