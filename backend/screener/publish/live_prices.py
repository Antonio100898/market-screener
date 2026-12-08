"""Prices every minute (P-22): the active release's market fields, re-priced from the newest quote.

The release stays as published. Every minute, while a company's market is open, its
quote is read from Yahoo (twenty symbols per request) and the company is re-priced with
the export's own steps: P/E, P/TBV, dividend yield, price statistics, market cap and the
query columns. The exchange rates those rows need (`USDJPY=X` and others) are read in the same
requests, so USD values follow the current rate. The result replaces the member's row in
`company_market`, the one place a release member's market fields live.

While any market is open, every pair the rows need is read each cycle (one direction; the
inverse only when Yahoo has no answer for it), and a row whose rate moved is re-priced even when
its own market is closed: its price stays, its USD values follow today's rate. A rate Yahoo
answers without is missing: the USD values and cross-currency valuation that need it are
withheld, as the export withholds them. A rate whose request failed stays in use, marked cached,
only as long as the export's cached-rate rule allows (sync._usable_cached_fx). A row whose stored
values did not change is not rewritten.

Only a company whose stored data re-prices to exactly its current row at that row's quote
and rates is live-priced. Any other keeps its current price; when its statements are in its
quote currency, its USD values still follow today's rate. When Yahoo refuses or fails
requests, the interval doubles (up to 15 minutes) and every price keeps its own time.
"""
from __future__ import annotations

import copy
import json
import pickle
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from ..engine import profiles, store, sync
from ..engine.assumed_view import _captured_rate
from .company_projection import MARKET_FIELDS, project_companies, split_market, to_usd
from ..db.company_query_schema import MARKET_COLUMNS, company_market, live_market_state
from ..db.company_query_schema import company_projection_live as projection
from .display_publication import digest, market_columns
from ..db.postgres import active_data_release, company_snapshot, release_company
from ..sources.prices import Quote, YahooPriceProvider

SPARK_URL = "https://query1.finance.yahoo.com/v7/finance/spark"
BATCH = 20                # Yahoo's spark endpoint answers at most twenty symbols
FETCH_THREADS = 4
MIN_INTERVAL, MAX_INTERVAL = 60, 900
# Query-column values the release's projection adds to the shipped row (company_projection).
PROJECTION_KEYS = ("mcap", "mcapUsd", "priceUsd", "netNet", "pncav", "pe3", "pe", "dividendYield")
# Local hours a market can print a quote, extended sessions included; weekends never.
_SESSIONS = {"America/New_York": ((4, 0), (20, 0)), "Asia/Tokyo": ((9, 0), (15, 30))}


def market_open(timezone_name: str | None, now: datetime) -> bool:
    zone = timezone_name if timezone_name in _SESSIONS else "America/New_York"
    local = now.astimezone(ZoneInfo(zone))
    (open_h, open_m), (close_h, close_m) = _SESSIONS[zone]
    return local.weekday() < 5 and (open_h, open_m) <= (local.hour, local.minute) < (close_h, close_m)


def _symbol(ticker: str) -> str:
    """Yahoo's symbol: one-letter share classes use a dash (BRK.B -> BRK-B), as for charts."""
    symbol = ticker.strip().upper()
    head, _, tail = symbol.rpartition(".")
    return f"{head}-{tail}" if head.isalpha() and len(tail) == 1 and tail.isalpha() else symbol


def fetch_quotes(http, symbols: list[str], currencies: dict[str, str], now: datetime) -> tuple[dict[str, Quote], bool]:
    """Quotes for up to twenty symbols, and whether Yahoo refused or failed the request."""
    try:
        response = http.get(SPARK_URL, params={"symbols": ",".join(symbols), "range": "1d", "interval": "5m",
                                               "includePrePost": "true"})
        if response.status_code != 200:
            return {}, True
        results = response.json()["spark"]["result"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {}, True
    quotes = {}
    for result in results or ():
        try:
            chart = result["response"][0]
        except (KeyError, IndexError, TypeError):
            continue
        quote = YahooPriceProvider._quote_from(chart, now=now, expected_currency=currencies.get(result.get("symbol"), "USD"))
        if quote is not None:
            quotes[result["symbol"]] = quote
    return quotes, False


def _fx_symbols(pair: tuple[str, str]) -> tuple[str, str]:
    """Yahoo's direct and inverse symbols of a rate: `USDJPY=X` is JPY per USD."""
    base, counter = pair
    return f"{base}{counter}=X", f"{counter}{base}=X"


def _expected(pair: tuple[str, str], symbol: str) -> str:
    """The currency a rate symbol is quoted in: `USDJPY=X` in JPY, `JPYUSD=X` in USD."""
    return pair[1] if symbol == _fx_symbols(pair)[0] else pair[0]


def _same(a: dict | None, b: dict | None) -> bool:
    """Whether two rate records price a row alike; a newer time alone changes nothing."""
    key = lambda record: None if record is None else (record["rate"], record["source"], bool(record.get("cached")))
    return key(a) == key(b)


def _follow_rate(market: dict, currency: str, record: dict | None) -> dict:
    """A market row's USD values at another USD rate, for a row whose statements are in its quote
    currency: there the rate converts size alone, so its local price and valuation stay."""
    row = {key: value for key, value in market.items() if key != "fx"}
    shell = {"quote_currency": currency, "reporting_currency": currency}
    sync._set_fx(shell, record)
    if "fx" in shell:
        row["fx"] = shell["fx"]
    for key, amount in (("mcapUsd", "mcap"), ("priceUsd", "price")):
        if key in row:
            row[key] = to_usd({"quote_currency": currency, "fx": row.get("fx")}, row.get(amount))
    return row


def _rate(pair: tuple[str, str], quotes: dict[str, Quote]) -> dict | None:
    """The rate of one pair from this cycle's quotes, direct preferred, as the export records it."""
    direct, inverse = _fx_symbols(pair)
    if direct in quotes:
        quote, price, source = quotes[direct], quotes[direct].price, f"yahoo-fx:{direct}"
    elif inverse in quotes:
        quote, price, source = quotes[inverse], 1 / quotes[inverse].price, f"yahoo-fx:{inverse}:inverted"
    else:
        return None
    return {"base": pair[0], "counter": pair[1], "rate": float(price), "asof": quote.asof.isoformat(), "source": source}


def _pack(value) -> bytes:
    return zlib.compress(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL), 1)


def _unpack(raw: bytes):
    return pickle.loads(zlib.decompress(raw))


def _assumed_market(fixed: dict | None, shared, market: dict) -> dict | None:
    """The assumed view's market fields: its own, and the strict row's where the two agree."""
    return None if fixed is None else {**fixed, **{key: market[key] for key in shared if key in market}}


def _moved_rates(last: dict, rates: dict) -> dict:
    """A row's rates this cycle; one that prices alike keeps its last record."""
    current = {}
    for pair, previous in last.items():
        record = rates.get(pair, previous)
        current[pair] = previous if _same(record, previous) else record
    return current


def _release_quote(row: dict) -> Quote | None:
    """The quote the release priced the row with, rebuilt from its own fields."""
    if not row.get("price") or not row.get("price_asof"):
        return None
    stamp = lambda value: datetime.fromisoformat(value) if value else None
    return Quote(price=Decimal(str(row["price"])), asof=stamp(row["price_asof"]), source=row.get("price_source") or "yahoo",
                 session=row.get("price_session"), market_state=row.get("market_state"),
                 market_timezone=row.get("market_timezone"), market_state_asof=stamp(row.get("market_state_asof")))


@dataclass
class Member:
    security_id: int
    ticker: str
    symbol: str
    currency: str
    timezone: str | None
    base: bytes          # the stored row as export reads it, before pricing
    carried: dict        # released fields the export carries into every pricing
    shared: frozenset    # market fields the assumed view shares with the strict row
    fixed: dict | None   # the assumed view's other market fields; None without an assumed view
    quote: Quote
    rates: dict          # the rate of each currency pair the row needs, or None when missing
    written: str = ""    # digest of the market row last stored


@dataclass
class Follower:
    """A company that keeps its published price but whose USD values follow today's rate."""
    security_id: int
    currency: str
    payload: dict
    assumed: dict | None
    rates: dict


def _stored(payload: dict, assumed: dict | None) -> tuple[dict, dict | None, dict, str]:
    """A market row as stored: JSON round trip, its query columns, and the digest of all three."""
    payload, assumed = json.loads(json.dumps(payload)), json.loads(json.dumps(assumed))
    columns = market_columns(payload)
    return payload, assumed, columns, digest([payload, assumed, columns])


class Repricer:
    """The export's pricing steps for one stored row (sync.export, quote-only path)."""

    def __init__(self, conn):
        self.conn = conn

    def __call__(self, base: dict, quote: Quote, carried: dict, rates: dict) -> dict:
        row = copy.deepcopy(base)
        sync._set_quote(row, quote)
        sync._set_fx_records(row, {pair: rates.get(pair) for pair in sync._fx_pairs(row)})
        if carried.get("price_history_warning"):
            row["price_history_warning"] = carried["price_history_warning"]
        sync.apply_price(row, row.get("price"))
        closes = store.price_history(self.conn, row["cik"]) if row.get("listed") in sync.PRICEABLE_LISTINGS else []
        sync._attach_price_basis(self.conn, row, closes, carried)
        row["price_stats"] = sync._price_stats_row(row, closes)
        if carried.get("index_memberships"):
            row["index_memberships"] = carried["index_memberships"]
        row.update(profiles.enrich(row))
        sync._price_the_ratio_history(row, closes or [])
        sync.ship_row(row)
        projected = project_companies([row])[0]
        return {**row, **{key: projected[key] for key in PROJECTION_KEYS}}


class LivePrices:
    def __init__(self, engine, sqlite_path: Path, *, http=None, clock=lambda: datetime.now(timezone.utc),
                 log=lambda message: print(f"live prices: {message}", flush=True)):
        self.engine, self.sqlite_path, self.clock, self.log = engine, Path(sqlite_path), clock, log
        self.http = http or httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        self.release_id, self.members, self.excluded, self.interval = None, {}, 0, MIN_INTERVAL
        self.followers: dict[int, Follower] = {}
        self.rates: dict = {}       # the newest rate read of each pair, for the cached-rate rule
        self.inverse: set = set()   # pairs Yahoo quotes only as their inverse

    def load(self, release_id: int) -> None:
        """Hold, per release member, the stored row that re-prices to its current row."""
        started = time.perf_counter()
        with self.engine.connect() as connection:
            rows = connection.execute(select(projection.c.security_id, projection.c.ticker, projection.c.enriched_payload,
                                             projection.c.assumed_payload, company_snapshot.c.payload_sha256)
                                      .join(release_company, (release_company.c.release_id == projection.c.release_id)
                                            & (release_company.c.security_id == projection.c.security_id))
                                      .join(company_snapshot, company_snapshot.c.snapshot_id == release_company.c.snapshot_id)
                                      .where(projection.c.release_id == release_id)).all()
        conn = store.connect(self.sqlite_path)
        try:
            holdings = store.insider_holdings_by_cik(conn)
            reprice, members, followers = Repricer(conn), {}, {}
            for security_id, ticker, released, assumed, snapshot_sha in rows:
                cik, quote = released.get("cik"), _release_quote(released)
                # the released rate keeps its cached mark, so the row re-prices exactly
                rates = {pair: _captured_rate(released, dict(zip(("base", "counter"), pair)))
                         for pair in sync._fx_pairs(released)}
                for pair, record in rates.items():
                    self.rates.setdefault(pair, record)
                carried = {key: released[key] for key in ("price_history_warning", "index_memberships") if key in released}
                currency = sync._quote_currency(released)
                if currency != "USD" and sync._reporting_currency(released) == currency:
                    followers[security_id] = Follower(security_id, currency, split_market(released)[1],
                                                      split_market(assumed)[1], rates)
                snapshot = conn.execute("SELECT data FROM snapshot WHERE cik = ?", (cik,)).fetchone()
                # the stored snapshot must be the released one: a newer derivation is not yet checked
                if (quote is None or "data_availability" in released or snapshot is None or snapshot["data"] is None
                        or released.get("listed") not in sync.PRICEABLE_LISTINGS
                        or digest(json.loads(snapshot["data"])) != snapshot_sha):
                    continue
                base = next(iter(store.dashboard_rows(conn, [cik], holdings=holdings)), None)
                if base is None:
                    continue
                try:
                    own = reprice(base, quote, carried, rates)
                except Exception:
                    continue
                if any(released.get(key) != value for key, value in own.items()):
                    continue     # the stored data no longer re-prices to the release exactly
                shared = frozenset(key for key in MARKET_FIELDS.intersection(own)
                                   if assumed is not None and assumed.get(key) == own[key])
                fixed = None if assumed is None else {key: value for key, value in assumed.items()
                                                      if key in MARKET_FIELDS and key not in shared}
                market = {key: value for key, value in own.items() if key in MARKET_FIELDS}
                members[security_id] = Member(security_id, ticker, _symbol(ticker), currency,
                                              released.get("market_timezone"), _pack(base), carried, shared, fixed,
                                              quote, rates, _stored(market, _assumed_market(fixed, shared, market))[3])
                followers.pop(security_id, None)
        finally:
            conn.close()
        self.release_id, self.members, self.followers = release_id, members, followers
        self.excluded = len(rows) - len(members)
        self.log(f"release {release_id}: {len(members)} companies re-price exactly, {self.excluded} keep the release "
                 f"price ({len(followers)} of them with USD values at today's rate) "
                 f"({time.perf_counter() - started:.0f}s)")

    def _fetch(self, currencies: dict[str, str], now: datetime):
        """Quotes for the symbols, twenty per request; the symbols whose request failed; failures; requests."""
        symbols = list(currencies)
        batches = [symbols[start:start + BATCH] for start in range(0, len(symbols), BATCH)]
        quotes, unanswered, refused = {}, set(), 0
        with ThreadPoolExecutor(FETCH_THREADS) as pool:
            for batch, (found, failed) in zip(batches, pool.map(
                    lambda batch: fetch_quotes(self.http, batch, currencies, now), batches)):
                quotes.update(found)
                refused += failed
                if failed:
                    unanswered.update(batch)
        return quotes, unanswered, refused, len(batches)

    def _current_rates(self, pairs, quotes, unanswered, now) -> dict:
        """Each pair's rate this cycle. A failed request keeps the newest rate read while the export's
        cached-rate rule allows it, marked cached; a rate Yahoo answered without is missing."""
        rates = {}
        for pair in pairs:
            record = _rate(pair, quotes)
            if record is not None:
                self.rates[pair] = record
            elif unanswered.intersection(_fx_symbols(pair)):
                record = sync._usable_cached_fx(self.rates.get(pair), now.date())
            rates[pair] = record
        return rates

    def cycle(self) -> None:
        """One pass: quotes and exchange rates for open markets, re-priced rows for those that moved."""
        with self.engine.connect() as connection:
            active = connection.scalar(select(active_data_release.c.release_id))
        if active is None:
            return
        if active != self.release_id:
            self.load(active)
        now = self.clock()
        due = [member for member in self.members.values() if market_open(member.timezone, now)]
        # while any served market trades, every row's rates follow today's rate, its own market open or not
        holders = (*self.members.values(), *self.followers.values())
        trading = any(market_open(zone, now) for zone in _SESSIONS)
        pairs = {pair for holder in holders for pair in holder.rates} if trading else set()
        asked = {pair: _fx_symbols(pair)[pair in self.inverse] for pair in pairs}
        currencies = {member.symbol: member.currency for member in due}
        currencies.update({symbol: _expected(pair, symbol) for pair, symbol in asked.items()})
        quotes, unanswered, refused, requests = self._fetch(currencies, now)
        # a direction Yahoo answered without: the other one, once
        retry = {_fx_symbols(pair)[pair not in self.inverse]: pair for pair, symbol in asked.items()
                 if symbol not in quotes and symbol not in unanswered}
        if retry:
            found, failed, more, extra = self._fetch({symbol: _expected(pair, symbol) for symbol, pair in retry.items()}, now)
            quotes.update(found)
            unanswered |= failed
            refused, requests = refused + more, requests + extra
            for symbol, pair in retry.items():
                if symbol in found:
                    self.inverse ^= {pair}
        rates = self._current_rates(pairs, quotes, unanswered, now)
        moved = []
        for member in self.members.values():
            quote = quotes.get(member.symbol, member.quote)   # a closed market's price stays
            current = _moved_rates(member.rates, rates)
            if (quote.price, quote.asof) != (member.quote.price, member.quote.asof) or current != member.rates:
                moved.append((member, quote, current))
        values = self._repriced(moved, now) + self._followed(rates, now)
        written = self._store(values)
        self.interval = (min(MAX_INTERVAL, self.interval * 2) if requests and refused > requests // 2
                         else max(MIN_INTERVAL, self.interval // 2))
        status = "SLOWED" if self.interval > MIN_INTERVAL else ("LIVE" if due else "MARKETS_CLOSED")
        note = (f"Yahoo refused or failed {refused} of {requests} requests; prices update every "
                f"{self.interval // 60} minutes until it recovers." if refused else None)
        with self.engine.begin() as connection:
            priced = connection.scalar(select(func.count()).select_from(company_market).where(
                company_market.c.release_id == active, company_market.c.repriced_at.is_not(None)))
            connection.execute(update(live_market_state).where(live_market_state.c.singleton_id == 1).values(
                release_id=active, updated_at=now, status=status, interval_seconds=self.interval, priced=priced,
                excluded=self.excluded, note=note, generation=live_market_state.c.generation + (1 if written else 0)))
        if refused or written:
            self.log(f"{len(due)} open, {len(quotes)} quoted, {len(rates)} rates, {written} re-priced, "
                     f"{refused}/{requests} requests failed")

    def _repriced(self, moved, now) -> list[dict]:
        """Market rows of re-priced members whose stored values changed."""
        conn = store.connect(self.sqlite_path)
        values = []
        try:
            reprice = Repricer(conn)
            for member, quote, rates in moved:
                try:
                    new = reprice(_unpack(member.base), quote, member.carried, rates)
                    payload = {key: value for key, value in new.items() if key in MARKET_FIELDS}
                    # JSON round trip: exactly what export would have written, or the row is skipped
                    payload, assumed, columns, written = _stored(
                        payload, _assumed_market(member.fixed, member.shared, payload))
                except Exception:
                    continue
                if written != member.written:
                    values.append(dict(release_id=self.release_id, security_id=member.security_id, repriced_at=now,
                                       payload=payload, assumed_payload=assumed, **columns))
                member.quote, member.rates, member.written = quote, rates, written
        finally:
            conn.close()
        return values

    def _followed(self, rates, now) -> list[dict]:
        """Market rows of companies outside live pricing whose USD rate moved."""
        values = []
        for follower in self.followers.values():
            current = _moved_rates(follower.rates, rates)
            if current == follower.rates:
                continue
            record = current.get(("USD", follower.currency))
            payload = _follow_rate(follower.payload, follower.currency, record)
            assumed = follower.assumed
            if assumed is not None and assumed.get("fx") == follower.payload.get("fx"):
                assumed = _follow_rate(assumed, follower.currency, record)
            payload, assumed, columns, _ = _stored(payload, assumed)
            if (payload, assumed) != (follower.payload, follower.assumed):
                values.append(dict(release_id=self.release_id, security_id=follower.security_id, repriced_at=now,
                                   payload=payload, assumed_payload=assumed, **columns))
            follower.payload, follower.assumed, follower.rates = payload, assumed, current
        return values

    def _store(self, values) -> int:
        if values:
            statement = insert(company_market).values(values)
            with self.engine.begin() as connection:
                connection.execute(statement.on_conflict_do_update(
                    constraint="pk_company_market", set_={name: statement.excluded[name] for name in (
                        "repriced_at", "payload", "assumed_payload", *MARKET_COLUMNS)}))
        return len(values)

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            started = time.monotonic()
            try:
                self.cycle()
            except Exception as error:   # a bad minute must not end live prices
                self.log(f"cycle failed: {error!r}"[:300])
            stop.wait(max(5.0, self.interval - (time.monotonic() - started)))


def start(engine, sqlite_path: Path, stop: threading.Event) -> threading.Thread:
    thread = threading.Thread(target=LivePrices(engine, sqlite_path).run, args=(stop,), name="live-prices", daemon=True)
    thread.start()
    return thread
