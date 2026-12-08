"""Prices every minute (P-22): market hours, Yahoo's twenty-symbol answers, and re-pricing."""
from datetime import datetime, timezone
from decimal import Decimal

from screener.publish import live_prices
from screener.publish.display_publication import market_columns
from screener.engine import store
from screener.sources.prices import Quote


def test_markets_are_open_only_in_their_local_session_on_weekdays():
    wednesday_ny_9am = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc)
    assert live_prices.market_open("America/New_York", wednesday_ny_9am)
    assert live_prices.market_open(None, wednesday_ny_9am)                 # unknown zone: US hours
    assert not live_prices.market_open("America/New_York", datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc))
    assert not live_prices.market_open("America/New_York", datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc))  # Saturday
    assert live_prices.market_open("Asia/Tokyo", datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc))            # 10:00 JST
    assert not live_prices.market_open("Asia/Tokyo", wednesday_ny_9am)                                        # 23:00 JST


def test_yahoo_symbols_follow_the_chart_convention():
    assert live_prices._symbol("BRK.B") == "BRK-B"
    assert live_prices._symbol("7203.T") == "7203.T"
    assert live_prices._symbol("aapl") == "AAPL"


class FakeHttp:
    def __init__(self, status, body=None):
        self.status, self.body, self.params = status, body, None

    def get(self, url, params):
        self.params = params
        return type("Response", (), {"status_code": self.status, "json": lambda _: self.body})()


def _chart(symbol, price, currency="USD"):
    return {"symbol": symbol, "response": [{"meta": {"currency": currency, "symbol": symbol, "regularMarketPrice": price,
                                                     "regularMarketTime": 1796292000,
                                                     "exchangeTimezoneName": "America/New_York"},
                                            "timestamp": [1796292000], "indicators": {"quote": [{"close": [price]}]}}]}


def test_twenty_symbol_answers_become_quotes_and_refusals_are_reported():
    now = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    http = FakeHttp(200, {"spark": {"result": [_chart("AAPL", 101.5), {"symbol": "BAD"}]}})
    quotes, refused = live_prices.fetch_quotes(http, ["AAPL", "BAD"], {"AAPL": "USD"}, now)
    assert not refused and set(quotes) == {"AAPL"} and quotes["AAPL"].price == Decimal("101.5")
    assert http.params["symbols"] == "AAPL,BAD"
    assert live_prices.fetch_quotes(FakeHttp(429), ["AAPL"], {}, now) == ({}, True)


def test_repricing_uses_the_export_steps(tmp_path):
    conn = store.connect(tmp_path / "s.db")
    base = {"cik": "0000000001", "ticker": "T", "listed": "y", "ttm_eps": 2.0, "tbvps": 4.0, "shares": 100,
            "annual_eps": {"2025": 2.0}, "sector": "Industrials"}
    quote = Quote(price=Decimal("10"), asof=datetime(2026, 12, 3, 15, tzinfo=timezone.utc), source="yahoo")
    row = live_prices.Repricer(conn)(base, quote, {}, {})
    assert (row["price"], row["pe"], row["ptbv"], row["mcap"]) == (10.0, 5.0, 2.5, 1000.0)
    assert market_columns(row)["pe"] == 5.0 and "price" not in base


def test_current_rate_moves_usd_values_and_a_missing_rate_withholds_them(tmp_path):
    conn = store.connect(tmp_path / "s.db")
    base = {"cik": "E00001", "ticker": "7203.T", "listed": "y", "quote_currency": "JPY", "currency": "JPY",
            "reporting_currency": "JPY", "ttm_eps": 100.0, "shares": 1000, "sector": "Industrials"}
    quote = Quote(price=Decimal("3000"), asof=datetime(2026, 12, 3, 1, tzinfo=timezone.utc), source="yahoo")
    fx = lambda symbol, price: Quote(price=Decimal(str(price)), asof=datetime(2026, 12, 3, 1, tzinfo=timezone.utc), source="yahoo")
    pair = ("USD", "JPY")
    reprice = live_prices.Repricer(conn)
    at_150 = reprice(base, quote, {}, {pair: live_prices._rate(pair, {"USDJPY=X": fx("USDJPY=X", 150)})})
    at_160 = reprice(base, quote, {}, {pair: live_prices._rate(pair, {"JPYUSD=X": fx("JPYUSD=X", 0.00625)})})
    missing = reprice(base, quote, {}, {pair: live_prices._rate(pair, {})})
    assert (at_150["mcapUsd"], at_160["mcapUsd"], missing["mcapUsd"]) == (20000.0, 18750.0, None)
    assert at_160["fx"]["source"] == "yahoo-fx:JPYUSD=X:inverted" and "fx" not in missing
    assert at_150["pe"] == at_160["pe"] == missing["pe"] == 30.0   # one currency on both sides: no rate needed


def test_freshness_names_the_newest_filing_used_and_how_far_its_source_was_searched():
    from screener.publish.company_queries import freshness
    row = {"cik": "0000320193", "sources": {
        "eps": {"form": "10-K", "accn": "A-1", "filed": "2026-11-03", "end": "2026-09-26", "tag": "x"},
        "debt": {"form": "10-Q", "accn": "A-0", "filed": "2026-08-01", "end": "2026-06-27"}, "note": "text"},
        "data_pending": {"accession": "A-2", "filed": "2026-12-01"}}
    checked = {"through": {"SEC": "2026-12-02", "EDINET": None}, "checked_at": "2026-12-03T05:00:00+00:00"}
    assert freshness(row, checked) == {
        "source": "SEC", "newest_filing_used": {"form": "10-K", "accn": "A-1", "filed": "2026-11-03", "end": "2026-09-26"},
        "filings_checked_through": "2026-12-02", "checked_at": "2026-12-03T05:00:00+00:00",
        "newer_filing_pending": {"accession": "A-2", "filed": "2026-12-01"}}
    japanese = freshness({"cik": "E01772", "sources": {}}, checked)
    assert (japanese["source"], japanese["filings_checked_through"], japanese["newest_filing_used"]) == ("EDINET", None, None)
    assert freshness({"cik": "1"}, None)["checked_at"] is None


def test_a_release_priced_at_a_cached_rate_re_prices_exactly_from_its_own_fields(tmp_path):
    from screener.engine.assumed_view import _captured_rate
    conn = store.connect(tmp_path / "s.db")
    base = {"cik": "E00001", "ticker": "7203.T", "listed": "y", "quote_currency": "JPY", "currency": "JPY",
            "reporting_currency": "JPY", "ttm_eps": 100.0, "shares": 1000, "sector": "Industrials"}
    quote = Quote(price=Decimal("3000"), asof=datetime(2026, 12, 3, 1, tzinfo=timezone.utc), source="yahoo")
    cached = {"base": "USD", "counter": "JPY", "rate": 150.0, "asof": "2026-12-01T06:00:00+00:00",
              "source": "yahoo-fx:USDJPY=X", "cached": True}
    released = live_prices.Repricer(conn)(base, quote, {}, {("USD", "JPY"): cached})
    assert released["fx"]["cached"] is True and "fx_warning" not in released   # the shipped rate says it is cached
    rates = {("USD", "JPY"): _captured_rate(released, {"base": "USD", "counter": "JPY"})}
    assert live_prices.Repricer(conn)(base, quote, {}, rates) == released
