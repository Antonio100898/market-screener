"""Comparison point for the switch to storage (docs/source-storage-plan.md, step 1).

Fills a temporary cache folder in today's layout from ``local/data`` for the
companies in ``backend/screener/data/quick_check.json`` (each company's latest stored
annual report), runs today's per-company derive on it, and writes every result,
with the checksums of the files it read, to one JSON file. After the switch, the same companies derived from storage must
give the same results.

    backend/.venv/bin/python -m local.baseline OUT.json
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from screener import sync  # noqa: E402
from screener.sources.cover import primary_document_cache_path  # noqa: E402
from screener.sources.edinet_mapper import build_edinet_companyfacts, merge_companyfacts  # noqa: E402

from screener.storage.source_files import open_local  # noqa: E402

QUICK = Path(__file__).resolve().parent.parent / "backend/screener/data/quick_check.json"


def main(out: str) -> int:
    files = open_local()
    records = {}
    for listing in files.all("edinet_daily_list"):
        for row in json.loads(files.read(listing)).get("results") or []:
            records[row["docID"]] = row

    companies = json.loads(QUICK.read_text())["companies"]
    results = {}
    with tempfile.TemporaryDirectory() as folder:
        cache = Path(folder)
        for company in companies:
            cik, ticker = company["cik"], company["ticker"]
            inputs = []
            if cik.startswith("E"):
                found = files.latest("edinet_archive", cik)
                if found is None:
                    results[cik] = "no stored archive"
                    continue
                archive = files.read(found)
                inputs.append(found.sha256)
                (cache / "edinet").mkdir(exist_ok=True)
                (cache / "edinet" / f"{found.accession}.zip").write_bytes(archive)
                bundle = merge_companyfacts(
                    None, build_edinet_companyfacts(records[found.accession], archive, ticker=ticker))
                (cache / f"companyfacts_{cik}.json").write_text(json.dumps(bundle))
            else:
                found = files.latest("sec_company_facts", cik)
                if found is None:
                    results[cik] = "no stored facts"
                    continue
                (cache / f"companyfacts_{cik}.json").write_bytes(files.read(found))
                inputs.append(found.sha256)
                document = files.latest("sec_main_document", cik)
                if document is not None:
                    path = primary_document_cache_path(
                        cache, document.accession, document.url.rsplit("/", 1)[1])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(files.read(document))
                    inputs.append(document.sha256)
            _, result = sync._derive_cached_worker((cik, ticker, None, str(cache)))
            results[cik] = {"inputs": inputs, "result": result}
            print(cik, ticker, result[0] if result else None, flush=True)
    Path(out).write_text(json.dumps(results, sort_keys=True, default=str, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
