import json
import re
from decimal import Decimal

import pytest

from screener.engine import filing_corrections

# A company (CIK) or one exact filing (accession number).
CIK = re.compile(r"^\d{10}(-\d{2}-\d{6})?$")


def _flatten(value):
    if isinstance(value, list):
        for item in value:
            yield from _flatten(item)
    elif isinstance(value, str):
        yield value


def test_every_correction_says_why_and_names_a_company():
    tables = json.loads(filing_corrections.PATH.read_text(encoding="utf-8"))
    assert tables
    for name, table in tables.items():
        assert table["about"].strip(), name
        for entry in table["entries"]:
            assert any(CIK.match(text) for text in _flatten(entry["key"])), (name, entry["key"])


def test_loaded_tables_keep_python_types():
    tables = filing_corrections.load()
    assert isinstance(tables["presentation_scale_accessions"], frozenset)
    scales = tables["annual_eps_presentation_scales"]
    key = ("0001131312", "0001213900-23-023118", 2021)
    assert scales[key] == Decimal("0.001") and isinstance(scales[key], Decimal)


@pytest.mark.parametrize("change, message", [
    (lambda t: t["annual_eps_withhold"].update(about=""), "say why"),
    (lambda t: t["annual_eps_withhold"]["entries"].append(t["annual_eps_withhold"]["entries"][0]),
     "duplicate"),
])
def test_a_bad_file_is_refused(tmp_path, change, message):
    tables = json.loads(filing_corrections.PATH.read_text(encoding="utf-8"))
    change(tables)
    path = tmp_path / "corrections.json"
    path.write_text(json.dumps(tables), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        filing_corrections.load(path)


def test_values_round_trip_through_json():
    from datetime import date
    value = (frozenset({2023, 2024}), (("Tag", Decimal("-1")),), {"k": date(2025, 12, 31)})
    assert filing_corrections.decode(json.loads(json.dumps(filing_corrections.encode(value)))) == value

