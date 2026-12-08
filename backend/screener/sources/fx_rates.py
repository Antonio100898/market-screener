"""Historical exchange rates: stored sources and the one lookup every conversion uses.

The Federal Reserve's H.10 release is the source for every currency it covers: one
noon buying rate in New York per business day, back to 1971. A currency H.10 does
not cover comes from Yahoo's daily history of ``USD<currency>=X``. Each answer is
stored exactly as downloaded through ``source_files`` (kinds ``frb_h10`` and
``yahoo_fx``, the latter per currency, first in full and then one month per run as
``yahoo_fx_recent``); an answer is kept only when a closed day changed (a moved live
quote alone is not a change), next to the older versions. Rates are read from the newest version. A new version that no
longer carries a day the previous one held is reported and records that previous
version (metadata ``keeps``), so the lost days stay available from it.

``StoredRates.rate`` answers "the rate of a pair on a date" for every historical
conversion; each answer names its source. The live rate comes from the quote provider.
"""
from __future__ import annotations

import functools
import io
import json
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from bisect import bisect_right
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx

MAX_AGE_DAYS = 7  # a rate older than this is not the rate of the date asked
FED_URL = "https://www.federalreserve.gov/releases/h10/data/FRB_h10_xml.zip"
FED_KIND = "frb_h10"
YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/USD{currency}=X"
             "?period1=0&period2=4102444800&interval=1d")
YAHOO_KIND = "yahoo_fx"
YAHOO_RECENT_URL = "https://query1.finance.yahoo.com/v8/finance/chart/USD{currency}=X?range=1mo&interval=1d"
YAHOO_RECENT_KIND = "yahoo_fx_recent"
RECENTS_PER_FULL = 30  # after this many recent answers the full history is taken again
_MAX_XML_BYTES = 256 * 1024 * 1024
_DAILY = "9"  # H.10's code for business-day frequency

# currency -> (source label, {day: currency units per one USD})
Series = dict[str, tuple[str, dict[date, Decimal]]]


def download_fed(files, http=None):
    """Store the current H.10 package when its days changed."""
    data = _get(FED_URL, http)
    return _store_full(files, data, parse_fed(data), url=FED_URL, kind=FED_KIND, company=None,
                       parse=parse_fed, recent_kind=None)


def download_yahoo(files, currency: str, http=None):
    """Keep one currency's Yahoo daily history current: the full history first, then a
    month's answer per run, stored only when a closed day changed. The full history is
    taken again after ``RECENTS_PER_FULL`` stored months, or when the month would leave a gap."""
    fulls, every_recent = files.all(YAHOO_KIND, currency), files.all(YAHOO_RECENT_KIND, currency)
    recents = _later(every_recent, fulls)
    if fulls and len(recents) < RECENTS_PER_FULL:
        url = YAHOO_RECENT_URL.format(currency=currency)
        data = _get(url, http)
        new = parse_yahoo(data)
        _, current = _effective(files, fulls, every_recent, parse_yahoo)[currency]
        _, month = new[currency]
        if min(month) <= max(current):  # overlaps the stored history: no gap
            if all(current.get(day) == value for day, value in month.items()):
                return recents[0] if recents else fulls[0]
            return files.put(data, url=url, kind=YAHOO_RECENT_KIND, company=currency)
    url = YAHOO_URL.format(currency=currency)
    data = _get(url, http)
    return _store_full(files, data, parse_yahoo(data), url=url, kind=YAHOO_KIND, company=currency,
                       parse=parse_yahoo, recent_kind=YAHOO_RECENT_KIND)


def download(files, currencies, http=None, log=print) -> list[str]:
    """H.10, then Yahoo for each of ``currencies`` the stored H.10 does not cover. One
    source's failure does not stop the others; the failures are returned as warnings."""
    warnings = []

    def attempt(label, fetch):
        try:
            stored = fetch()
            log(f"{label} exchange rates: newest stored version {stored.sha256[:12]}, {stored.size} bytes")
        except Exception as error:  # one source's failure must not stop the rest
            warnings.append(f"{label} exchange rates were not refreshed: {error}")
            log(warnings[-1])

    attempt("Federal Reserve H.10", lambda: download_fed(files, http))
    if not stored_rates(files).fed_currencies:
        warnings.append("No H.10 release is stored, so the currencies it does not cover are unknown; "
                        "Yahoo exchange rates were not refreshed")
        log(warnings[-1])
        return warnings
    for currency in uncovered(currencies, files):
        attempt(f"Yahoo {currency}", lambda: download_yahoo(files, currency, http))
    return warnings


def uncovered(currencies, files=None) -> list[str]:
    """The currencies, other than USD, the stored H.10 release does not carry."""
    covered = stored_rates(files).fed_currencies
    return sorted({c.upper() for c in currencies if c and c.upper() != "USD"} - covered)


def _get(url: str, http) -> bytes:
    client = http or httpx.Client(timeout=120.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
    try:
        response = client.get(url)
        response.raise_for_status()
        return response.content
    finally:
        if http is None:
            client.close()


def _store_full(files, data: bytes, new: Series, *, url, kind, company, parse, recent_kind):
    """Store a full history when its days changed. One that no longer holds a day the
    current history holds is reported and records the version that keeps it."""
    fulls = files.all(kind, company)  # newest first
    metadata = None
    if fulls:
        if parse(files.read(fulls[0])) == new:  # same closed days: only live fields moved
            return fulls[0]
        recents = files.all(recent_kind, company) if recent_kind else []
        lost = dropped_days(_effective(files, fulls, recents, parse), new)
        if lost:
            print(f"WARNING: the new {kind} answer no longer holds {sum(lost.values())} published days "
                  f"({lost}); they stay available from version {fulls[0].sha256[:12]}",
                  file=sys.stderr, flush=True)
            metadata = {"dropped_days": lost, "keeps": fulls[0].sha256}
    return files.put(data, url=url, kind=kind, company=company, metadata=metadata)


def _later(recents, fulls):
    """The recent answers stored after the newest full history."""
    return [r for r in recents if not fulls or r.fetched_at > fulls[0].fetched_at]


def dropped_days(old: Series, new: Series) -> dict[str, int]:
    """Per currency, how many days ``old`` holds that ``new`` does not."""
    lost = {currency: len(days.keys() - new.get(currency, ("", {}))[1].keys())
            for currency, (_, days) in old.items()}
    return {currency: count for currency, count in sorted(lost.items()) if count}


def parse_fed(package: bytes) -> Series:
    """H.10 daily rates per currency as currency units per one USD.

    Series ``RXI_N.B.JA`` (JPY) are quoted in currency units per USD; series
    ``RXI$US_N.B.EU`` (EUR, GBP, AUD, NZD) in USD per currency unit and are
    inverted here. Days without a rate (``ND``, holidays) are left out.
    """
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        names = [info for info in archive.infolist() if info.filename.endswith("_data.xml")]
        if len(names) != 1 or names[0].file_size > _MAX_XML_BYTES:
            raise ValueError("H.10 package must hold one data file of bounded size")
        xml = archive.read(names[0])
    out: Series = {}
    for _, element in ET.iterparse(io.BytesIO(xml)):
        if not element.tag.endswith("}Series"):
            continue
        attributes, name = element.attrib, element.get("SERIES_NAME", "")
        usd_per_unit = name.startswith("RXI$US_N.B.")
        if (attributes.get("FREQ") == _DAILY and attributes.get("UNIT_MULT") == "1"
                and (usd_per_unit or name.startswith("RXI_N.B."))):
            days = {}
            for obs in element:
                if obs.get("OBS_STATUS") != "A":
                    continue
                try:
                    value = Decimal(obs.get("OBS_VALUE"))
                    day = date.fromisoformat(obs.get("TIME_PERIOD"))
                except (InvalidOperation, TypeError, ValueError):
                    continue
                if value.is_finite() and value > 0:
                    days[day] = 1 / value if usd_per_unit else value
            out[attributes["CURRENCY"]] = (f"frb-h10:{name}", days)
        element.clear()
    if "JPY" not in out or "EUR" not in out:
        raise ValueError("H.10 package lacks its daily currency series")
    return out


def parse_yahoo(data: bytes) -> Series:
    """Yahoo's daily closes of ``USD<currency>=X`` (currency units per USD), dated in the
    exchange's own time zone. The bar of the session still trading is not a close."""
    result = json.loads(data)["chart"]["result"][0]
    meta = result["meta"]
    symbol, currency = meta["symbol"], meta["currency"]
    if symbol != f"USD{currency}=X" or meta.get("dataGranularity") != "1d":
        raise ValueError(f"unexpected Yahoo rate series {symbol} {meta.get('dataGranularity')}")
    zone = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
    live = meta.get("regularMarketTime")
    days = {}
    for stamp, close in zip(result.get("timestamp") or (), result["indicators"]["quote"][0]["close"]):
        if close is None or stamp == live:
            continue
        value = Decimal(str(close))
        if value.is_finite() and value > 0:
            days[datetime.fromtimestamp(stamp, timezone.utc).astimezone(zone).date()] = value
    if not days:
        raise ValueError(f"Yahoo returned no daily rates for {symbol}")
    return {currency: (f"yahoo-fx:{symbol}", days)}


class StoredRates:
    """Rate lookups over stored series (currency units per USD)."""

    def __init__(self, series: Series, fed_currencies=None):
        self._series = {currency: (name, sorted(days.items()))
                        for currency, (name, days) in series.items()}
        self.fed_currencies = frozenset(series if fed_currencies is None else fed_currencies)

    def currencies(self) -> list[str]:
        return sorted(self._series)

    def _per_usd(self, currency: str, day: date, max_age: int):
        name, days = self._series.get(currency, (None, ()))
        index = bisect_right(days, (day, Decimal("Infinity"))) - 1
        if index < 0 or (day - days[index][0]).days > max_age:
            return None
        published, value = days[index]
        return value, published, name

    def rate(self, base: str, counter: str, day: date,
             max_age_days: int = MAX_AGE_DAYS) -> dict | None:
        """Counter units per base unit on ``day``: the latest stored day on or before it,
        at most ``max_age_days`` older; else None. A pair of two non-USD currencies
        is crossed through USD, and its source says so."""
        base, counter = base.upper(), counter.upper()
        if base == counter:
            return {"base": base, "counter": counter, "rate": Decimal(1),
                    "asof": day.isoformat(), "source": "identity"}
        sides = [(1, None, "") if currency == "USD" else self._per_usd(currency, day, max_age_days)
                 for currency in (base, counter)]
        if None in sides:
            return None
        (base_value, base_day, base_name), (counter_value, counter_day, counter_name) = sides
        names = [name for name in (base_name, counter_name) if name]
        return {
            "base": base, "counter": counter,
            "rate": counter_value / base_value,
            "asof": min(d for d in (base_day, counter_day) if d is not None).isoformat(),
            "source": "/".join(names) + (" via USD" if len(names) == 2 else ""),
        }


def merge(versions: list[Series]) -> Series:
    """One series per currency from versions, newest first: a day takes the newest
    version that has it."""
    merged: Series = {}
    for version in reversed(versions):
        for currency, (name, days) in version.items():
            merged[currency] = (name, {**merged.get(currency, (name, {}))[1], **days})
    return merged


def _effective(files, fulls, recents, parse, index: int = 0, before: str | None = None) -> Series:
    """A full history (``fulls`` newest first) with the recent answers stored after it,
    plus the days of the older full history it records keeping, with that one's own."""
    full = fulls[index]
    later = [r for r in recents if r.fetched_at > full.fetched_at and (before is None or r.fetched_at < before)]
    series = merge([*(parse(files.read(r)) for r in later), parse(files.read(full))])
    keeps = (json.loads(full.metadata or "null") or {}).get("keeps")
    older = next((j for j, f in enumerate(fulls) if j > index and f.sha256 == keeps), None)
    if older is None:
        return series
    return merge([series, _effective(files, fulls, recents, parse, older, full.fetched_at)])


def _by_company(files, kind: str) -> dict:
    """Per company (None for H.10), every stored version, newest first."""
    versions: dict = {}
    for file in files.all(kind):
        versions.setdefault(file.company, []).append(file)
    return versions


@functools.cache
def _local_files(root: str | None):
    from ..storage.source_files import open_local
    return open_local(root)


_loaded: tuple[tuple, StoredRates] = ((), StoredRates({}))


def stored_rates(files=None) -> StoredRates:
    """H.10 for every currency it covers, stored Yahoo history for the rest: each the
    newest full history plus the recent answers stored after it, re-read only when a
    new version lands."""
    global _loaded
    files = files or _local_files(os.getenv("SCREENER_SOURCE_ROOT"))
    recents = _by_company(files, YAHOO_RECENT_KIND)
    sources = [(fulls, [], parse_fed) for fulls in _by_company(files, FED_KIND).values()]
    sources += [(fulls, recents.get(currency, []), parse_yahoo)
                for currency, fulls in sorted(_by_company(files, YAHOO_KIND).items())]
    key = tuple((fulls[0].sha256, *(r.sha256 for r in _later(later, fulls))) for fulls, later, _ in sources)
    if key != _loaded[0]:
        loaded = [(_effective(files, fulls, later, parse), parse) for fulls, later, parse in sources]
        fed = merge([series for series, parse in loaded if parse is parse_fed])
        yahoo = {currency: value for series, parse in loaded if parse is parse_yahoo
                 for currency, value in series.items() if currency not in fed}
        _loaded = (key, StoredRates({**yahoo, **fed}, fed_currencies=fed))
    return _loaded[1]
