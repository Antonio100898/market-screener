import json
import math

import pytest
from sqlalchemy import create_engine

from screener.publish.company_projection import project_companies
from screener.publish.display_publication import DisplayReleasePreparer, canonical_bytes, typed_projection


def projected_row():
    row = dict(ticker="ABT", cik="0000001800", price=10, shares=100, pe=5,
               graham_profile="OPERATING")
    return {**row, **project_companies([row])[0]}


def test_typed_columns_use_projected_values():
    row = projected_row()
    values = typed_projection(row, ordinal=7, security_id=1, input_bundle_sha256="a" * 64)
    assert (values["market"]["market_cap"], values["market"]["pe"]) == (1000, 5)
    assert not {"criteria_passed", "enterprising_gap", "enterprising_verdict"} & values.keys()
    assert values["assumption_status"] == "UNAVAILABLE"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, "10", True])
def test_nonfinite_or_nonnumber_query_value_is_rejected(bad):
    row = projected_row()
    row["mcapUsd"] = bad
    with pytest.raises(ValueError, match="display field"):
        typed_projection(row, ordinal=0, security_id=1, input_bundle_sha256="a" * 64)


def test_canonical_input_bytes_are_stable_and_reject_nonfinite_values():
    assert canonical_bytes({"b": 2, "a": 1}) == canonical_bytes({"a": 1, "b": 2})
    with pytest.raises(ValueError):
        canonical_bytes({"price": math.nan})


@pytest.mark.parametrize("mode,limitations", [("unknown", ["test"]), ("regression_import", []), ("caller_captured_enrichment", [""])])
def test_capture_mode_and_financial_gate_limits_are_explicit(mode, limitations):
    preparer = DisplayReleasePreparer(create_engine("sqlite://"), None)
    with pytest.raises(ValueError):
        preparer.prepare([], capture_mode=mode, limitations=limitations)


def test_release_part_holds_no_market_field_and_both_parts_rebuild_each_view():
    from screener.publish.company_projection import MARKET_FIELDS
    from screener.publish.display_publication import merged
    row = projected_row()
    assumed = {**row, "pe": None, "assumption_mode": {"status": "APPLIED"}}
    values = typed_projection(row, ordinal=0, security_id=1, input_bundle_sha256="a" * 64, assumed_row=assumed)
    market = values["market"]
    assert not MARKET_FIELDS & (set(values["enriched_payload"]) | set(values["assumed_payload"]))
    assert market["payload"]["price"] == 10 and market["assumed_payload"]["pe"] is None
    assert merged(values["enriched_payload"], market["payload"]) == row
    assert merged(values["assumed_payload"], market["assumed_payload"]) == assumed
    assert merged(None, {}) is None


def test_row_stream_reads_prepared_rows_one_at_a_time_or_a_whole_array():
    from screener.publish.display_publication import PreparedDisplayRelease, RowStream, canonical_bytes, joined_rows
    rows = [{"ticker": "A", "note": "a},{b"}, {"ticker": "B", "name": "株式会社"}]
    prepared = PreparedDisplayRelease(1, "a" * 64, b"{}", tuple(canonical_bytes(row) for row in rows))
    assert joined_rows(prepared) == canonical_bytes(rows)
    assert list(RowStream(prepared)) == rows and len(RowStream(prepared)) == 2
    whole = PreparedDisplayRelease(1, "a" * 64, b"{}", canonical_bytes(rows))
    assert list(RowStream(whole)) == rows and joined_rows(whole) == canonical_bytes(rows)
    with pytest.raises(ValueError):
        list(RowStream(PreparedDisplayRelease(1, "a" * 64, b"{}", (b"[1]",))))
