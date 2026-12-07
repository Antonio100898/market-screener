"""The assumed-zero detail view is published only from the evidence that derived the released snapshot."""
import json
import sqlite3

import pytest

from screener.engine import assumed_view
from screener.publish.display_publication import digest

BASE = dict(ticker="ABT", cik="0000001800", price=10, fx={"base": "USD", "counter": "JPY", "rate": 150},
            annual_ratios={"2025": {"pe": 5}})
SNAPSHOT = {"cik": "0000001800", "debt": None}


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE snapshot (cik TEXT, data TEXT)")
    connection.execute("INSERT INTO snapshot VALUES (?, ?)", (SNAPSHOT["cik"], json.dumps(SNAPSHOT)))
    return connection


def view(conn, monkeypatch, shipped, released=digest(SNAPSHOT)):
    monkeypatch.setattr(assumed_view, "assumed_row", lambda *_, **__: shipped)
    return assumed_view._view(conn, None, released, BASE)


def test_applied_view_discloses_basis_and_keeps_captured_market_inputs(conn, monkeypatch):
    shipped = {**BASE, "annual_ratios": {"2025": {"pe": 5, "debt_to_equity": 0.0}},
               "assumed_zero": {"fields": ["long_term_debt"], "ratios": {"2025": ["debt_to_equity"]}}}
    row, reason = view(conn, monkeypatch, shipped)
    assert reason is None
    assert row["assumption_mode"] == {"requested": True, "status": "APPLIED", "applied": ["long_term_debt"], "details": [],
                                      "note": assumed_view.NOTE, "basis_sha256": digest(BASE)}


@pytest.mark.parametrize("released, shipped, reason", [
    ("0" * 64, {**BASE, "assumed_zero": {"fields": [], "ratios": {}}}, assumed_view.EVIDENCE_CHANGED),
    (digest(SNAPSHOT), None, assumed_view.DERIVATION_FAILED),
    (digest(SNAPSHOT), {**BASE, "fx": {**BASE["fx"], "rate": 151}, "assumed_zero": {"fields": [], "ratios": {}}},
     assumed_view.MARKET_DIFFERS),
])
def test_unavailable_view_names_why_strict_values_are_shown(conn, monkeypatch, released, shipped, reason):
    assert view(conn, monkeypatch, shipped, released) == (None, reason)


def test_parent_view_is_reused_only_for_the_same_exported_row(monkeypatch):
    derived, loaded = [], []
    monkeypatch.setattr(assumed_view, "ordered_map", lambda function, chunks, workers, path: derived.extend(chunks) or [])
    load = lambda ids: loaded.extend(ids) or {1: b'{"ticker":"ABT"}'}
    result = assumed_view.build([(1, "a" * 64, BASE), (2, "b" * 64, {**BASE, "price": 11}), (3, "c" * 64, BASE)],
                                "screener.db", reusable={1: digest(BASE), 2: digest(BASE), 3: digest(BASE)}, load=load, workers=1)
    assert result == {1: (b'{"ticker":"ABT"}', None)} and sorted(loaded) == [1, 3]
    # 2's exported row changed; 3's parent view could not be read: both are derived again
    assert sorted(item[0] for chunk in derived for item in chunk) == [2, 3]


def test_current_rate_is_the_captured_one_while_the_stored_series_prices_history():
    stored = {"base": "USD", "counter": "JPY", "rate": 155.0, "asof": "later", "source": "yahoo-fx:USDJPY=X",
              "closes": [("2025-03-31", 150.0)]}
    captured = {**BASE, "fx": {"base": "USD", "counter": "JPY", "rate": 150, "asof": "export", "source": "yahoo-fx:USDJPY=X"}}
    assert assumed_view._captured_rate(captured, stored) == {**stored, "rate": 150, "asof": "export"}
    assert assumed_view._captured_rate({**BASE, "fx": None}, stored) is None
    assert assumed_view._captured_rate(captured, None) is None


def test_assumed_view_ships_the_engine_201_fields(monkeypatch):
    from types import SimpleNamespace
    from screener.engine import sync
    ttm = dict(ttm_net_income=12.0, ttm_operating_cash_flow=20.0, ttm_free_cash_flow=15.0, ttm_fcf_margin=0.15,
               ttm_cash_flow_basis="ttm", dividend_sources={"per_share_withheld": {"2024": "withheld"}},
               sources={"ttm_net_income": {"tag": "us-gaap:NetIncomeLoss"}})
    monkeypatch.setattr(assumed_view.evidence, "EvidenceLoader", lambda conn, client: SimpleNamespace(load=lambda cik, ticker: None))
    monkeypatch.setattr(assumed_view.sync, "_derive_evidence", lambda bundle, assume_absent_zero: ("ok", {**ttm, "annual_ratios": {}}))
    monkeypatch.setattr(assumed_view.store, "price_history", lambda conn, cik: [])
    monkeypatch.setattr(assumed_view.store, "fx_history", lambda conn, base, counter: None)
    row = assumed_view.assumed_row(None, {"ticker": "ABT", "cik": "0000001800", "price": 10.0, "annual_ratios": {}},
                                   client=SimpleNamespace(cache_dir=None))
    assert {key: row[key] for key in ttm} == ttm and set(row) <= sync.SHIPPED_FIELDS | {"assumed_zero"}


def test_unchanged_company_reuses_its_derivation_until_its_evidence_changes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    calls = []
    from helpers import source_files, store_company_facts
    files = source_files()
    client = SimpleNamespace(cache_dir=tmp_path, files=files)
    loader = SimpleNamespace(load=lambda cik, ticker: None, identity=lambda cik, ticker: (ticker, None),
                             edgar=client)
    monkeypatch.setattr(assumed_view.evidence, "EvidenceLoader", lambda conn, client: loader)
    monkeypatch.setattr(assumed_view.sync, "_derive_evidence",
                        lambda bundle, assume_absent_zero: calls.append(1) or ("ok", {"debt": len(calls)}))
    store_company_facts(files, "0000001800", b"{}")
    derive = lambda sha="a" * 64, base=BASE: assumed_view._derive_assumed(None, base, client, sha)

    assert derive() == ("ok", {"debt": 1})
    assert derive("a" * 64, {**BASE, "price": 11}) == ("ok", {"debt": 1})  # a new price
    assert len(calls) == 1
    assert derive("b" * 64) == ("ok", {"debt": 2})          # another strict snapshot
    store_company_facts(files, "0000001800", b'{"facts": "amended"}')
    assert derive("b" * 64) == ("ok", {"debt": 3})          # a changed retained file
    monkeypatch.setattr(assumed_view.store, "ENGINE_VERSION", assumed_view.store.ENGINE_VERSION + 1)
    assert derive("b" * 64) == ("ok", {"debt": 4})          # another engine
    assert assumed_view._derive_assumed(None, BASE, client, None) == ("ok", {"debt": 5})  # no snapshot named: never reused
    assert derive("b" * 64) == ("ok", {"debt": 4})


def test_a_year_without_any_report_shows_no_assumed_zeros(monkeypatch):
    from types import SimpleNamespace
    derived = {"annual_ratios": {"2023": {"revenue": None}, "2024": {"revenue": None}, "2025": {"revenue": None}}}
    monkeypatch.setattr(assumed_view.evidence, "EvidenceLoader", lambda conn, client: SimpleNamespace(load=lambda cik, ticker: None))
    monkeypatch.setattr(assumed_view.sync, "_derive_evidence", lambda bundle, assume_absent_zero: ("ok", json.loads(json.dumps(derived))))
    monkeypatch.setattr(assumed_view.store, "price_history", lambda conn, cik: [])
    monkeypatch.setattr(assumed_view.store, "fx_history", lambda conn, base, counter: None)
    base = {"ticker": "NEW", "cik": "0000000001", "price": 10.0, "annual_ratios": {"2025": {"revenue": None}},
            "annual_net_income": {"2024": 3.0}}
    row = assumed_view.assumed_row(None, base, client=SimpleNamespace(cache_dir=None))
    # 2023 has no filed figure at all: no cell, so the table shows "-" rather than $0*
    assert sorted(row["annual_ratios"]) == ["2024", "2025"]
    assert sorted(row["assumed_zero"]["ratios"]) == ["2024", "2025"]
    listing = assumed_view.assumed_row(None, {**base, "annual_ratios": {}, "annual_net_income": {}},
                                       client=SimpleNamespace(cache_dir=None))
    assert listing["annual_ratios"] == {} and listing["assumed_zero"]["ratios"] == {}
