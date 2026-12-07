"""The real-company regression gate must include final UI calculations."""

from screener.checks.regress import _flat, _fx_history_for_row, _merged_row, _price_history_for_row


def test_only_current_quote_fields_are_volatile_not_historical_multiples():
    row = {
        "price": 100.0,
        "price_asof": "2026-08-23T00:00:00+00:00",
        "market_cap": 1_000_000.0,
        "dividend_yield": 2.5,
        "annual_ratios": {"2025": {"price": 90.0, "pe": 12.0, "pb": 3.0}},
    }

    flat = _flat(row)

    assert "price" not in flat and "price_asof" not in flat
    assert flat["market_cap"] == 1_000_000.0
    assert flat["dividend_yield"] == 2.5
    assert flat["annual_ratios.2025.price"] == 90.0
    assert flat["annual_ratios.2025.pe"] == 12.0
    assert flat["annual_ratios.2025.pb"] == 3.0


def test_regression_prices_history_only_for_resolved_listings(monkeypatch):
    calls = []

    def fake_price_history(conn, cik):
        calls.append((conn, cik))
        return [{"date": "2025-12-31", "close": 10.0}]

    monkeypatch.setattr("screener.checks.regress.store.price_history", fake_price_history)

    assert _price_history_for_row(object(), "0000000001", {"listed": None}) == []
    assert calls == []

    conn = object()
    assert _price_history_for_row(conn, "0000000002", {"listed": "y"}) == [
        {"date": "2025-12-31", "close": 10.0}
    ]
    assert calls == [(conn, "0000000002")]


def test_regression_reuses_export_fx_history_for_foreign_statements(monkeypatch):
    calls = []

    def fake_fx_history(conn, base, counter):
        calls.append((conn, base, counter))
        return {"base": base, "counter": counter,
                "closes": [("2025-12-31", 0.8)]}

    monkeypatch.setattr("screener.checks.regress.store.fx_history", fake_fx_history)

    conn = object()
    assert _fx_history_for_row(conn, {"reporting_currency": "USD"}) is None
    assert calls == []
    assert _fx_history_for_row(conn, {"reporting_currency": "GBP"}) == {
        "base": "USD", "counter": "GBP", "closes": [("2025-12-31", 0.8)]}
    assert calls == [(conn, "USD", "GBP")]


def test_regression_starts_from_the_fresh_derive_and_keeps_only_export_fields():
    shipped = {"cik": "1", "ticker": "TEST", "price": 10.0, "listed": "y",
               "fx": {"rate": 1.4}, "data_pending": {"note": "old"},
               "reporting_currency": "CAD", "ttm_eps": 1.0}
    fresh = {"cik": "1", "ticker": "TEST", "ttm_eps": 2.0}

    merged = _merged_row(shipped, fresh)

    assert merged["ttm_eps"] == 2.0
    assert merged["price"] == 10.0 and merged["listed"] == "y" and merged["fx"]
    # fields the engine stopped emitting show as removed, not unchanged
    assert "data_pending" not in merged and "reporting_currency" not in merged


def test_pending_facts_with_nothing_recomputable_compare_the_stored_figures(tmp_path):
    from screener.engine import store
    from screener.checks.regress import _as_stored

    conn = store.connect(tmp_path / "regress.db")
    store.put_snapshot(conn, "1", "ok", {"cik": "1", "ticker": "TEST", "ttm_eps": 1.0})
    pending = {"data_pending": {"filed": "2026-11-25", "accession": "new", "note": "facts pending."}}
    store.put_snapshot(conn, "1", "pending_facts", pending)

    kept = _as_stored(conn, "1", "pending_facts", pending)

    assert kept["ttm_eps"] == 1.0 and kept["data_pending"]["accession"] == "new"
    recomputed = {"cik": "1", "ticker": "TEST", "ttm_eps": 2.0}
    assert _as_stored(conn, "1", "pending_facts", recomputed) is recomputed
    assert _as_stored(conn, "2", "pending_facts", pending) is pending
