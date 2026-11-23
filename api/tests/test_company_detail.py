"""Company detail overlay: assumptions never reach the strict P/E and P/TBV."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from screener import api, store


@pytest.fixture(autouse=True)
def fresh_quarterly_cache(monkeypatch):
    monkeypatch.setattr(api, "_quarterly_cache", {})


def test_overlay_keeps_strict_multiples_and_ships_no_assumption_report(tmp_path, monkeypatch):
    base = {"ticker": "TEST", "cik": "0000000001", "annual_ratios": {},
            "pe": None, "ptbv": 1.5}
    derived = {"cik": "0000000001", "ticker": "TEST",
               "annual_ratios": {2024: {"revenue": 5.0, "debt_to_equity": 0.5},
                                 2025: {"common_equity": 100.0, "revenue": 7.0}},
               "ttm_eps": 2.0, "tbvps": 4.0, "assumptions": ["goodwill", "debt"],
               "debt": 25.0, "long_term_debt": 25.0, "short_term_debt": 0.0,
               "sources": {"long_term_debt": {"tag": "us-gaap:LongTermDebtNoncurrent"}}}
    database = tmp_path / "detail.db"
    original_connect = store.connect
    monkeypatch.setattr(api.store, "connect", lambda: original_connect(database))
    monkeypatch.setattr(api, "_dashboard_payload", lambda: {"rows": [base]})
    monkeypatch.setattr(api, "_latest_quarterly_filing", lambda cik: None)
    monkeypatch.setattr(api.evidence, "EvidenceLoader",
                        lambda conn, edgar: SimpleNamespace(load=lambda cik, ticker: None))
    monkeypatch.setattr(api.sync, "_derive_evidence",
                        lambda bundle, assume_absent_zero: ("ok", dict(derived)))

    payload = TestClient(api.app).get("/company/TEST/dashboard").json()

    assert payload["pe"] is None and payload["ptbv"] == 1.5
    assert payload["debt"] == 25.0
    assert "assumption_mode" not in payload and "assumptions" not in payload
    assert payload["latest_quarterly_filing"] is None
    # what rests on a zero nobody reported, for the panel's "*" marks
    # long-term debt was filed, so only the silent short-term bucket is assumed
    assert payload["assumed_zero"] == {"fields": ["short_term_debt", "goodwill"],
                                       "ratios": {"2025": ["debt_to_equity"]}}


def test_ratio_gap_fill_reports_only_the_cells_it_set_to_zero():
    row = {"annual_ratios": {2024: {"revenue": 5.0, "debt_to_equity": 0.5},
                             2025: {"common_equity": 100.0},
                             2023: {"debt_to_equity": 0.2}}}

    filled = api._fill_assumed_ratio_gaps(row)

    assert filled == {"2023": ["revenue"], "2025": ["debt_to_equity", "revenue"]}


def test_failed_quarterly_lookup_is_omitted_and_retried_later(monkeypatch):
    calls = []

    class Edgar:
        def submissions(self, cik):
            calls.append(cik)
            raise RuntimeError("SEC unreachable")

    base = {"ticker": "TEST", "cik": "0000000001", "annual_ratios": {}}
    monkeypatch.setattr(api, "_edgar", Edgar())
    monkeypatch.setattr(api, "_dashboard_payload", lambda: {"rows": [base]})
    client = TestClient(api.app)

    monkeypatch.setattr(api.evidence, "EvidenceLoader", lambda conn, edgar: SimpleNamespace(
        load=lambda cik, ticker: (_ for _ in ()).throw(RuntimeError("no cache"))))
    first = client.get("/company/TEST/dashboard").json()
    second = client.get("/company/TEST/dashboard").json()

    assert "latest_quarterly_filing" not in first
    assert "latest_quarterly_filing" not in second
    assert calls == ["0000000001"]


def test_quarterly_lookup_is_cached(monkeypatch):
    calls = []

    class Edgar:
        def submissions(self, cik):
            calls.append(cik)
            return {"filings": {"recent": {}}}

    monkeypatch.setattr(api, "_edgar", Edgar())

    assert api._latest_quarterly_filing("0000000001") is None
    assert api._latest_quarterly_filing("0000000001") is None
    assert calls == ["0000000001"]


def test_missing_debt_against_positive_equity_is_a_disclosed_zero_ratio():
    row = {"annual_ratios": {2024: {"common_equity": 100.0, "debt_to_equity": 0.5},
                             2025: {"common_equity": 100.0}}}

    api._fill_assumed_ratio_gaps(row)

    assert row["annual_ratios"][2025]["debt_to_equity"] == 0


def test_rejected_debt_is_not_measurable_never_a_zero_ratio():
    row = {"annual_ratios": {2024: {"common_equity": 100.0, "debt_to_equity": 0.5},
                             2025: {"common_equity": 100.0,
                                    "combined_debt_rejected": "exceeds total assets"}}}

    api._fill_assumed_ratio_gaps(row)
    cell = row["annual_ratios"][2025]

    assert "debt_to_equity" not in cell
    assert "exceeds total assets" in cell["debt_to_equity_undefined"]


def test_not_measurable_reason_names_only_the_missing_input():
    row = {"annual_ratios": {2024: {"gross_margin": 40.0, "revenue": 10.0},
                             2025: {"revenue": 10.0}}}

    api._fill_assumed_ratio_gaps(row)
    reason = row["annual_ratios"][2025]["gross_margin_undefined"]

    assert "gross profit" in reason
    assert "same-year revenue" not in reason
    assert "zero denominator" not in reason


def test_award_percentage_is_zero_only_against_a_share_count():
    row = {"annual_ratios": {2025: {"bvps": 4.0}, 2024: {"revenue": 1.0}}}

    api._fill_assumed_ratio_gaps(row)

    assert row["annual_ratios"][2025]["award_pct"] == 0
    assert "award_pct" not in row["annual_ratios"][2024]
    assert "share count" in row["annual_ratios"][2024]["award_pct_undefined"]
