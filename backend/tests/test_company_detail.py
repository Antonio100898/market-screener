"""Company detail overlay: assumptions never reach the strict P/E and P/TBV."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from screener.engine import store
from screener.api import app as api
from screener.api.routes import routes
from screener.engine import evidence


@pytest.fixture(autouse=True)
def fresh_quarterly_cache(monkeypatch):
    monkeypatch.setattr(routes, "_quarterly_cache", {})


def test_overlay_keeps_strict_multiples_and_ships_no_assumption_report(tmp_path, monkeypatch):
    base = {"ticker": "TEST", "cik": "0000000001", "annual_ratios": {"2024": {"revenue": 5.0}, "2025": {"revenue": 7.0}},
            "pe": None, "ptbv": 1.5}
    derived = {"cik": "0000000001", "ticker": "TEST",
               "annual_ratios": {2024: {"revenue": 5.0, "debt_to_equity": 0.5},
                                 2025: {"common_equity": 100.0, "revenue": 7.0}},
               "ttm_eps": 2.0, "tbvps": 4.0, "assumptions": ["goodwill", "debt"],
               "debt": 25.0, "long_term_debt": 25.0, "short_term_debt": 0.0,
               "sources": {"long_term_debt": {"tag": "us-gaap:LongTermDebtNoncurrent"}}}
    database = tmp_path / "detail.db"
    original_connect = store.connect
    monkeypatch.setattr(routes.store, "connect", lambda: original_connect(database))
    monkeypatch.setattr(routes, "_dashboard_payload", lambda: {"rows": [base]})
    monkeypatch.setattr(routes, "_latest_quarterly_filing", lambda cik: None)
    monkeypatch.setattr(evidence, "EvidenceLoader",
                        lambda conn, edgar: SimpleNamespace(load=lambda cik, ticker: None))
    monkeypatch.setattr(routes.sync, "_derive_evidence",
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

    filled = routes._fill_assumed_ratio_gaps(row)

    assert filled == {"2023": ["revenue"], "2025": ["debt_to_equity", "revenue"]}


def test_failed_quarterly_lookup_is_omitted_and_retried_later(monkeypatch):
    calls = []

    class Edgar:
        def submissions(self, cik):
            calls.append(cik)
            raise RuntimeError("SEC unreachable")

    base = {"ticker": "TEST", "cik": "0000000001", "annual_ratios": {}}
    monkeypatch.setattr(routes, "_edgar", Edgar())
    monkeypatch.setattr(routes, "_dashboard_payload", lambda: {"rows": [base]})
    client = TestClient(api.app)

    monkeypatch.setattr(evidence, "EvidenceLoader", lambda conn, edgar: SimpleNamespace(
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

    monkeypatch.setattr(routes, "_edgar", Edgar())

    assert routes._latest_quarterly_filing("0000000001") is None
    assert routes._latest_quarterly_filing("0000000001") is None
    assert calls == ["0000000001"]


def test_missing_debt_against_positive_equity_is_a_disclosed_zero_ratio():
    row = {"annual_ratios": {2024: {"common_equity": 100.0, "debt_to_equity": 0.5},
                             2025: {"common_equity": 100.0}}}

    routes._fill_assumed_ratio_gaps(row)

    assert row["annual_ratios"][2025]["debt_to_equity"] == 0


def test_rejected_debt_is_not_measurable_never_a_zero_ratio():
    row = {"annual_ratios": {2024: {"common_equity": 100.0, "debt_to_equity": 0.5},
                             2025: {"common_equity": 100.0,
                                    "combined_debt_rejected": "exceeds total assets"}}}

    routes._fill_assumed_ratio_gaps(row)
    cell = row["annual_ratios"][2025]

    assert "debt_to_equity" not in cell
    assert "exceeds total assets" in cell["debt_to_equity_undefined"]


def test_not_measurable_reason_names_only_the_missing_input():
    row = {"annual_ratios": {2024: {"gross_margin": 40.0, "revenue": 10.0},
                             2025: {"revenue": 10.0}}}

    routes._fill_assumed_ratio_gaps(row)
    reason = row["annual_ratios"][2025]["gross_margin_undefined"]

    assert "gross profit" in reason
    assert "same-year revenue" not in reason
    assert "zero denominator" not in reason


def test_award_percentage_is_zero_only_against_a_share_count():
    row = {"annual_ratios": {2025: {"bvps": 4.0}, 2024: {"revenue": 1.0}}}

    routes._fill_assumed_ratio_gaps(row)

    assert row["annual_ratios"][2025]["award_pct"] == 0
    assert "award_pct" not in row["annual_ratios"][2024]
    assert "share count" in row["annual_ratios"][2024]["award_pct_undefined"]


def test_route_response_equals_the_previous_inline_overlay(monkeypatch):
    """The route now calls assumed_view.assumed_row; its response is the overlay it built inline before."""
    import json
    from datetime import date
    from screener.engine import sync
    base = {"ticker": "TEST", "cik": "0000000001", "price": 20.0, "quote_currency": "USD", "currency": "JPY",
            "reporting_currency": "JPY", "pe": 9.0, "ptbv": None, "annual_ratios": {"2025": {"revenue": 3.0e9}},
            "annual_revenue": {"2024": 2.0e9, "2025": 3.0e9}}
    derived = {"cik": "0000000001", "ticker": "TEST", "currency": "JPY", "reporting_currency": "JPY",
               "annual_ratios": {"2024": {"common_equity": 50.0e9}, "2025": {"revenue": 3.0e9, "common_equity": 60.0e9}},
               "ttm_eps": 300.0, "tbvps": 2000.0, "assumptions": ["debt", "goodwill"], "long_term_debt": 0.0,
               "short_term_debt": 0.0, "sources": {}}
    closes = [(date(2025, 3, 31), 18.0), (date(2024, 3, 29), 15.0)]
    fx = {"base": "USD", "counter": "JPY", "fetched_at": "2026-12-01", "asof": "2026-12-01", "rate": 150.0,
          "source": "yahoo-fx:USDJPY=X", "closes": [(date(2025, 3, 31), 149.0), (date(2024, 3, 29), 151.0)]}

    class Connection:
        def close(self):
            pass
    monkeypatch.setattr(routes, "_dashboard_payload", lambda: {"rows": [base]})
    monkeypatch.setattr(routes, "_latest_quarterly_filing", lambda cik: None)
    monkeypatch.setattr(routes.store, "connect", Connection)
    monkeypatch.setattr(evidence, "EvidenceLoader", lambda conn, edgar: SimpleNamespace(load=lambda cik, ticker: None))
    monkeypatch.setattr(routes.sync, "_derive_evidence", lambda bundle, assume_absent_zero: ("ok", json.loads(json.dumps(derived))))
    monkeypatch.setattr(routes.store, "price_history", lambda conn, cik: list(closes))
    monkeypatch.setattr(routes.store, "fx_history", lambda conn, base_currency, counter: dict(fx) if base_currency == "USD" else None)

    # the overlay exactly as the route built it before the shared builder
    row = {**base, **json.loads(json.dumps(derived))}
    records = {pair: (dict(fx) if pair[0] == "USD" else None) for pair in sync._fx_pairs(row)}
    sync._set_fx_records(row, records)
    sync.apply_price(row, row.get("price"))
    sync._price_the_ratio_history(row, list(closes), records.get((sync._quote_currency(row), sync._reporting_currency(row))))
    for key in routes._STRICT_KEYS:
        row[key] = base.get(key)
    filled = routes._fill_assumed_ratio_gaps(row)
    assumed = routes._assumed_fields(row)
    expected = sync.ship_row(row)
    expected["assumed_zero"] = {"fields": assumed, "ratios": filled}
    expected["latest_quarterly_filing"] = None

    response = TestClient(api.app).get("/company/TEST/dashboard").json()
    assert response == json.loads(json.dumps(expected))
    assert response["assumed_zero"]["fields"] and response["fx"]["rate"] == 150.0 and response["pe"] == 9.0
