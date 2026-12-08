"""Federal Reserve H.10 rates: direction, missing days, lookup bounds, storage versions."""
import io
import json
import zipfile
from datetime import date
from decimal import Decimal

import pytest
from datetime import datetime, timezone
from types import SimpleNamespace

from screener.sources import fx_rates
from screener.storage.source_files import open_local


def series(name, currency, observations, freq="9", unit_mult="1"):
    obs = "".join(f'<frb:Obs OBS_STATUS="{status}" OBS_VALUE="{value}" TIME_PERIOD="{day}" />'
                  for day, value, status in observations)
    return (f'<kf:Series CURRENCY="{currency}" FREQ="{freq}" SERIES_NAME="{name}" '
            f'UNIT="Currency" UNIT_MULT="{unit_mult}">{obs}</kf:Series>')


def package(*parts):
    xml = ('<?xml version="1.0"?><message:MessageGroup '
           'xmlns:message="m" xmlns:frb="f" xmlns:kf="k"><frb:DataSet>'
           + "".join(parts) + "</frb:DataSet></message:MessageGroup>")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("H10_data.xml", xml)
        archive.writestr("H10_struct.xml", "<x/>")
    return buffer.getvalue()


JPY = series("RXI_N.B.JA", "JPY", [("2024-12-30", "158.00", "A"), ("2024-12-31", "157.37", "A"),
                                   ("2025-01-01", "-9999", "ND"), ("2025-01-02", "157.80", "A")])
EUR = series("RXI$US_N.B.EU", "EUR", [("2024-12-31", "1.0351", "A"), ("2025-01-01", "-9999", "ND")])
EXTRA = (series("RXI_N.M.JA", "JPY", [("2024-12-01", "999", "A")], freq="129"),       # monthly
         series("JRXWTFB_N.B", "NA", [("2024-12-31", "123.4", "A")]))                 # an index
PACKAGE = package(JPY, EUR, *EXTRA)


def test_parse_normalizes_direction_and_leaves_no_data_days_missing():
    parsed = fx_rates.parse_fed(PACKAGE)
    assert set(parsed) == {"JPY", "EUR"}
    name, jpy = parsed["JPY"]
    assert name == "frb-h10:RXI_N.B.JA" and jpy[date(2024, 12, 31)] == Decimal("157.37")
    assert date(2025, 1, 1) not in jpy                                   # ND is missing, not zero
    name, eur = parsed["EUR"]
    assert name == "frb-h10:RXI$US_N.B.EU"
    assert eur[date(2024, 12, 31)] == 1 / Decimal("1.0351")              # USD per EUR, inverted
    assert date(2025, 1, 1) not in eur


def test_parse_refuses_a_package_without_daily_currency_series():
    with pytest.raises(ValueError):
        fx_rates.parse_fed(package(*EXTRA))


def test_rate_on_or_before_within_max_age_with_provenance():
    rates = fx_rates.StoredRates(fx_rates.parse_fed(PACKAGE))
    on = rates.rate("USD", "JPY", date(2024, 12, 31))
    assert on == {"base": "USD", "counter": "JPY", "rate": Decimal("157.37"),
                  "asof": "2024-12-31", "source": "frb-h10:RXI_N.B.JA"}
    holiday = rates.rate("USD", "JPY", date(2025, 1, 1))                 # the day before is used
    assert (holiday["rate"], holiday["asof"]) == (Decimal("157.37"), "2024-12-31")
    assert rates.rate("USD", "JPY", date(2025, 1, 9))["asof"] == "2025-01-02"   # 7 days: still valid
    assert rates.rate("USD", "JPY", date(2025, 1, 10)) is None           # 8 days: too old
    assert rates.rate("USD", "JPY", date(2024, 12, 29)) is None          # before the series
    assert rates.rate("USD", "ILS", date(2024, 12, 31)) is None          # not an H.10 currency


def test_rate_directions_and_cross_rate_via_usd():
    rates = fx_rates.StoredRates(fx_rates.parse_fed(PACKAGE))
    day = date(2024, 12, 31)
    assert rates.rate("EUR", "USD", day)["rate"] == Decimal("1.0351")
    assert rates.rate("USD", "EUR", day)["rate"] == 1 / Decimal("1.0351")
    cross = rates.rate("EUR", "JPY", day)
    assert cross["rate"] == pytest.approx(Decimal("157.37") * Decimal("1.0351"))
    assert cross["source"] == "frb-h10:RXI$US_N.B.EU/frb-h10:RXI_N.B.JA via USD"
    assert rates.rate("EUR", "JPY", date(2025, 1, 2))["asof"] == "2024-12-31"   # the older side
    assert rates.rate("JPY", "JPY", day)["rate"] == 1


class Http:
    """Answers each URL with its body (an exception is raised), else the default body."""

    def __init__(self, body=None, by_url=None):
        self.body, self.by_url, self.urls = body, by_url or {}, []

    def get(self, url):
        self.urls.append(url)
        body = self.by_url.get(url, self.body)
        if isinstance(body, Exception):
            raise body
        return SimpleNamespace(content=body, raise_for_status=lambda: None)


def yahoo(currency, closes, live=None, granularity="1d"):
    """A Yahoo chart answer for USD<currency>=X; ``live`` is the still-trading bar's stamp."""
    stamps = [int(datetime(*day, tzinfo=timezone.utc).timestamp()) for day, _ in closes]
    values = [value for _, value in closes]
    if live is not None:
        stamps.append(live)
        values.append(9.99)
    return json.dumps({"chart": {"result": [{
        "meta": {"symbol": f"USD{currency}=X", "currency": currency, "dataGranularity": granularity,
                 "exchangeTimezoneName": "Europe/London", "regularMarketTime": live or 0},
        "timestamp": stamps, "indicators": {"quote": [{"close": values}]}}]}}).encode()


def test_rates_come_from_the_newest_version_when_it_lost_no_day(tmp_path, capsys):
    files = open_local(tmp_path)
    fx_rates.download_fed(files, Http(PACKAGE))
    newer = package(series("RXI_N.B.JA", "JPY", [("2024-12-30", "158.00", "A"), ("2024-12-31", "157.37", "A"),
                                                 ("2025-01-02", "157.80", "A"), ("2025-01-03", "157.90", "A")]),
                    EUR)
    stored = fx_rates.download_fed(files, Http(newer))
    assert stored.metadata is None and "WARNING" not in capsys.readouterr().err
    reads = []
    real_read = files.read
    files.read = lambda file: reads.append(file.sha256) or real_read(file)
    rates = fx_rates.stored_rates(files)
    assert reads == [stored.sha256]                                      # the older version is not read
    assert rates.rate("USD", "JPY", date(2025, 1, 3))["rate"] == Decimal("157.90")


def test_download_keeps_versions_and_every_past_day(tmp_path, capsys):
    files = open_local(tmp_path)
    fx_rates.download_fed(files, Http(PACKAGE))
    fx_rates.download_fed(files, Http(PACKAGE))                                # unchanged: no new version
    assert len(files.all(fx_rates.FED_KIND)) == 1
    newer = package(series("RXI_N.B.JA", "JPY", [("2024-12-31", "157.40", "A"), ("2025-01-03", "157.90", "A")]),
                    EUR)
    stored = fx_rates.download_fed(files, Http(newer))
    assert len(files.all(fx_rates.FED_KIND)) == 2
    assert "no longer holds 2 published days ({'JPY': 2})" in capsys.readouterr().err
    assert json.loads(stored.metadata)["dropped_days"] == {"JPY": 2}
    rates = fx_rates.stored_rates(files)
    assert rates.rate("USD", "JPY", date(2024, 12, 31))["rate"] == Decimal("157.40")   # newest wins
    assert rates.rate("USD", "JPY", date(2024, 12, 30))["rate"] == Decimal("158.00")   # kept from the older
    assert rates.rate("USD", "JPY", date(2025, 1, 3))["rate"] == Decimal("157.90")


def test_download_refuses_to_store_an_unreadable_package(tmp_path):
    files = open_local(tmp_path)
    with pytest.raises(Exception):
        fx_rates.download_fed(files, Http(b"not a zip"))
    assert files.all(fx_rates.FED_KIND) == []


ILS = yahoo("ILS", [((2024, 12, 30), 3.66), ((2024, 12, 31), None), ((2025, 1, 2), 3.64)],
            live=int(datetime(2025, 1, 3, 15, tzinfo=timezone.utc).timestamp()))


def test_yahoo_history_is_units_per_usd_without_gaps_or_the_live_bar():
    name, days = fx_rates.parse_yahoo(ILS)["ILS"]
    assert name == "yahoo-fx:USDILS=X"
    assert days == {date(2024, 12, 30): Decimal("3.66"), date(2025, 1, 2): Decimal("3.64")}
    with pytest.raises(ValueError):
        fx_rates.parse_yahoo(yahoo("ILS", [((2024, 12, 1), 3.6)], granularity="1mo"))


def test_fed_where_it_covers_a_currency_else_stored_yahoo(tmp_path):
    files = open_local(tmp_path)
    fx_rates.download_fed(files, Http(PACKAGE))
    fx_rates.download_yahoo(files, "ILS", Http(ILS))
    fx_rates.download_yahoo(files, "JPY", Http(yahoo("JPY", [((2024, 12, 31), 999)])))
    rates = fx_rates.stored_rates(files)
    assert rates.rate("USD", "JPY", date(2024, 12, 31))["source"] == "frb-h10:RXI_N.B.JA"   # never Yahoo
    ils = rates.rate("USD", "ILS", date(2025, 1, 1))
    assert (ils["rate"], ils["asof"], ils["source"]) == (Decimal("3.66"), "2024-12-30", "yahoo-fx:USDILS=X")
    assert rates.rate("USD", "ILS", date(2025, 1, 10)) is None                           # same max age
    cross = rates.rate("EUR", "ILS", date(2024, 12, 31))
    assert cross["source"] == "frb-h10:RXI$US_N.B.EU/yahoo-fx:USDILS=X via USD"
    assert rates.rate("USD", "ARS", date(2024, 12, 31)) is None                           # nothing stored


def test_download_takes_yahoo_only_for_uncovered_currencies_and_survives_failures(tmp_path):
    files = open_local(tmp_path)
    http = Http(PACKAGE, {fx_rates.YAHOO_URL.format(currency="ILS"): ILS,
                          fx_rates.YAHOO_URL.format(currency="ARS"): OSError("yahoo down")})
    lines = []
    warnings = fx_rates.download(files, {"USD", "JPY", "EUR", "ILS", "ARS"}, http, log=lines.append)
    assert http.urls == [fx_rates.FED_URL, fx_rates.YAHOO_URL.format(currency="ARS"),
                         fx_rates.YAHOO_URL.format(currency="ILS")]
    assert warnings == ["Yahoo ARS exchange rates were not refreshed: yahoo down"]
    assert [f.company for f in files.all(fx_rates.YAHOO_KIND)] == ["ILS"]
    assert any(line.startswith("Yahoo ILS exchange rates: newest stored version") for line in lines)


def test_without_a_stored_fed_release_yahoo_is_not_guessed(tmp_path):
    files = open_local(tmp_path)
    http = Http(OSError("fed down"))
    warnings = fx_rates.download(files, {"ILS"}, http, log=lambda line: None)
    assert http.urls == [fx_rates.FED_URL]
    assert warnings[0].startswith("Federal Reserve H.10 exchange rates were not refreshed")
    assert "Yahoo exchange rates were not refreshed" in warnings[1]


def test_a_moved_live_quote_alone_stores_no_new_version(tmp_path, monkeypatch):
    monkeypatch.setattr(fx_rates, "RECENTS_PER_FULL", 0)                 # every run takes the full history
    files = open_local(tmp_path)
    first = fx_rates.download_yahoo(files, "ILS", Http(ILS))
    later = yahoo("ILS", [((2024, 12, 30), 3.66), ((2024, 12, 31), None), ((2025, 1, 2), 3.64)],
                  live=int(datetime(2025, 1, 3, 16, tzinfo=timezone.utc).timestamp()))
    assert later != ILS
    assert fx_rates.download_yahoo(files, "ILS", Http(later)) == first
    assert len(files.all(fx_rates.YAHOO_KIND)) == 1


def test_after_the_full_history_only_a_changed_month_is_stored_and_read(tmp_path):
    files = open_local(tmp_path)
    recent = fx_rates.YAHOO_RECENT_URL.format(currency="ILS")
    fx_rates.download_yahoo(files, "ILS", Http(ILS))
    month = yahoo("ILS", [((2025, 1, 2), 3.64), ((2025, 1, 3), 3.62)], live=5)
    stored = fx_rates.download_yahoo(files, "ILS", Http(by_url={recent: month}))
    assert stored.kind == fx_rates.YAHOO_RECENT_KIND
    again = yahoo("ILS", [((2025, 1, 2), 3.64), ((2025, 1, 3), 3.62)], live=6)
    assert fx_rates.download_yahoo(files, "ILS", Http(by_url={recent: again})) == stored   # nothing new
    assert len(files.all(fx_rates.YAHOO_RECENT_KIND)) == 1
    rates = fx_rates.stored_rates(files)
    assert rates.rate("USD", "ILS", date(2025, 1, 3))["rate"] == Decimal("3.62")
    assert rates.rate("USD", "ILS", date(2024, 12, 30))["rate"] == Decimal("3.66")


def test_a_month_that_leaves_a_gap_takes_the_full_history_again(tmp_path):
    files = open_local(tmp_path)
    fx_rates.download_yahoo(files, "ILS", Http(ILS))
    full = yahoo("ILS", [((2024, 12, 30), 3.66), ((2025, 1, 2), 3.64), ((2025, 3, 3), 3.70)])
    http = Http(full, {fx_rates.YAHOO_RECENT_URL.format(currency="ILS"): yahoo("ILS", [((2025, 3, 3), 3.70)])})
    stored = fx_rates.download_yahoo(files, "ILS", http)
    assert stored.kind == fx_rates.YAHOO_KIND and len(files.all(fx_rates.YAHOO_KIND)) == 2
    assert fx_rates.stored_rates(files).rate("USD", "ILS", date(2025, 3, 3))["rate"] == Decimal("3.70")


def test_full_history_again_after_enough_months_and_loads_read_only_what_follows_it(tmp_path, monkeypatch):
    monkeypatch.setattr(fx_rates, "RECENTS_PER_FULL", 2)
    files = open_local(tmp_path)
    recent = fx_rates.YAHOO_RECENT_URL.format(currency="ILS")
    fx_rates.download_yahoo(files, "ILS", Http(ILS))
    for day in (3, 6):
        fx_rates.download_yahoo(files, "ILS", Http(by_url={recent: yahoo("ILS", [((2025, 1, 2), 3.64),
                                                                                  ((2025, 1, day), 3.6)])}))
    full = yahoo("ILS", [((2024, 12, 30), 3.66), ((2025, 1, 2), 3.64), ((2025, 1, 3), 3.6), ((2025, 1, 6), 3.6)])
    newest = fx_rates.download_yahoo(files, "ILS", Http(full))
    assert newest.kind == fx_rates.YAHOO_KIND
    fx_rates.download_yahoo(files, "ILS", Http(by_url={recent: yahoo("ILS", [((2025, 1, 6), 3.6),
                                                                              ((2025, 1, 7), 3.5)])}))
    reads = []
    real_read = files.read
    files.read = lambda file: reads.append(file.kind) or real_read(file)
    rates = fx_rates.stored_rates(files)
    assert sorted(reads) == [fx_rates.YAHOO_KIND, fx_rates.YAHOO_RECENT_KIND]          # newest full + one month
    assert rates.rate("USD", "ILS", date(2025, 1, 7))["rate"] == Decimal("3.5")
