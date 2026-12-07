"""Prices every minute (P-22): the active release's market fields, re-priced from the newest quote.

The release stays as published. Every minute, while a company's market is open, its
quote is read from Yahoo (twenty symbols per request) and the company is re-priced with
the export's own steps: P/E, P/TBV, dividend yield, price statistics, market cap and the
query columns. The result is stored in `live_market` as the fields that differ from the
release; the query API lays them over the release rows.

Only a company whose stored data re-prices to exactly its released row at the released
quote is live-priced. Any other keeps its release price, and the count is reported. When
Yahoo refuses or fails requests, the interval doubles (up to 15 minutes) and every price
keeps its own time.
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
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from ..engine import profiles, store, sync
from ..engine.assumed_view import _captured_rate
from .company_projection import project_companies
from ..db.company_query_schema import MARKET_COLUMNS, live_market, live_market_state
from ..db.company_query_schema import release_company_projection as projection
from .display_publication import digest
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


def _pack(value) -> bytes:
    return zlib.compress(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL), 1)


def _unpack(raw: bytes):
    return pickle.loads(zlib.decompress(raw))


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
    released: bytes      # the release row's fields this re-pricing produces
    shared: bytes        # names of those fields the assumed view shares with the strict row
    quote_asof: datetime | None
    quote_price: Decimal | None


class Repricer:
    """The export's pricing steps for one stored row (sync.export, quote-only path)."""

    def __init__(self, conn):
        self.conn = conn

    def __call__(self, base: dict, quote: Quote, released: dict) -> dict:
        row = copy.deepcopy(base)
        sync._set_quote(row, quote)
        records = {pair: _captured_rate(released, store.fx_history(self.conn, *pair)) for pair in sync._fx_pairs(row)}
        sync._set_fx_records(row, records)
        if released.get("price_history_warning"):
            row["price_history_warning"] = released["price_history_warning"]
        sync.apply_price(row, row.get("price"))
        closes = store.price_history(self.conn, row["cik"]) if row.get("listed") in sync.PRICEABLE_LISTINGS else []
        sync._attach_price_basis(self.conn, row, closes, released)
        row["price_stats"] = sync._price_stats_row(row, closes)
        if released.get("index_memberships"):
            row["index_memberships"] = released["index_memberships"]
        row.update(profiles.enrich(row))
        pair = (sync._quote_currency(row), sync._reporting_currency(row))
        sync._price_the_ratio_history(row, closes or [], records.get(pair) or (
            sync._valuation_fx_history(self.conn, row) if pair[0] != pair[1] else None))
        sync.ship_row(row)
        projected = project_companies([row])[0]
        return {**row, **{key: projected[key] for key in PROJECTION_KEYS}}


def columns(row: dict) -> dict:
    """The query columns of a re-priced row, as `typed_projection` stores them."""
    return dict(market_cap=row.get("mcapUsd"), price=row.get("priceUsd"),
                off_high=(row.get("price_stats") or {}).get("pct_below_52w_high"), pe=row.get("pe"),
                pe3=row.get("pe3"), dividend_yield=row.get("dividendYield"), net_net=bool(row.get("netNet")))


class LivePrices:
    def __init__(self, engine, sqlite_path: Path, *, http=None, clock=lambda: datetime.now(timezone.utc),
                 log=lambda message: print(f"live prices: {message}", flush=True)):
        self.engine, self.sqlite_path, self.clock, self.log = engine, Path(sqlite_path), clock, log
        self.http = http or httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
        self.release_id, self.members, self.excluded, self.interval = None, {}, 0, MIN_INTERVAL

    def load(self, release_id: int) -> None:
        """Hold, per release member, the stored row that re-prices to its released row."""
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
            reprice, members, excluded = Repricer(conn), {}, 0
            for security_id, ticker, released, assumed, snapshot_sha in rows:
                cik, quote = released.get("cik"), _release_quote(released)
                snapshot = conn.execute("SELECT data FROM snapshot WHERE cik = ?", (cik,)).fetchone()
                # the stored snapshot must be the released one: a newer derivation is not yet checked
                if (quote is None or "data_availability" in released or snapshot is None or snapshot["data"] is None
                        or released.get("listed") not in sync.PRICEABLE_LISTINGS
                        or digest(json.loads(snapshot["data"])) != snapshot_sha):
                    excluded += 1
                    continue
                base = next(iter(store.dashboard_rows(conn, [cik], holdings=holdings)), None)
                if base is None:
                    excluded += 1
                    continue
                try:
                    own = reprice(base, quote, released)
                except Exception:
                    excluded += 1
                    continue
                if any(released.get(key) != value for key, value in own.items()):
                    excluded += 1     # the stored data no longer re-prices to the release exactly
                    continue
                shared = sorted(key for key in own if assumed is not None and assumed.get(key) == own[key])
                members[security_id] = Member(security_id, ticker, _symbol(ticker), sync._quote_currency(released),
                                              released.get("market_timezone"), _pack(base), _pack(own), _pack(shared),
                                              quote.asof, quote.price)
        finally:
            conn.close()
        self.release_id, self.members, self.excluded = release_id, members, excluded
        with self.engine.begin() as connection:   # an earlier release's live fields no longer apply
            connection.execute(delete(live_market).where(live_market.c.release_id != release_id))
        self.log(f"release {release_id}: {len(members)} companies re-price exactly, {excluded} keep the release price "
                 f"({time.perf_counter() - started:.0f}s)")

    def cycle(self) -> None:
        """One pass: quotes for open markets, re-priced rows for the quotes that moved."""
        with self.engine.connect() as connection:
            active = connection.scalar(select(active_data_release.c.release_id))
        if active is None:
            return
        if active != self.release_id:
            self.load(active)
        now = self.clock()
        due = [member for member in self.members.values() if market_open(member.timezone, now)]
        refused = 0
        quotes: dict[str, Quote] = {}
        batches = [due[start:start + BATCH] for start in range(0, len(due), BATCH)]
        with ThreadPoolExecutor(FETCH_THREADS) as pool:
            for found, failed in pool.map(lambda batch: fetch_quotes(
                    self.http, [m.symbol for m in batch], {m.symbol: m.currency for m in batch}, now), batches):
                quotes.update(found)
                refused += failed
        moved = [(member, quotes[member.symbol]) for member in due if member.symbol in quotes
                 and (quotes[member.symbol].price, quotes[member.symbol].asof) != (member.quote_price, member.quote_asof)]
        written = self._write(moved, now) if moved else 0
        self.interval = (min(MAX_INTERVAL, self.interval * 2) if batches and refused > len(batches) // 2
                         else max(MIN_INTERVAL, self.interval // 2))
        status = "SLOWED" if self.interval > MIN_INTERVAL else ("LIVE" if due else "MARKETS_CLOSED")
        note = (f"Yahoo refused or failed {refused} of {len(batches)} requests; prices update every "
                f"{self.interval // 60} minutes until it recovers." if refused else None)
        with self.engine.begin() as connection:
            priced = connection.scalar(select(func.count()).select_from(live_market).where(live_market.c.release_id == active))
            connection.execute(update(live_market_state).where(live_market_state.c.singleton_id == 1).values(
                release_id=active, updated_at=now, status=status, interval_seconds=self.interval, priced=priced,
                excluded=self.excluded, note=note, generation=live_market_state.c.generation + (1 if written else 0)))
        if refused or written:
            self.log(f"{len(due)} open, {len(quotes)} quoted, {written} re-priced, {refused}/{len(batches)} requests failed")

    def _write(self, moved, now) -> int:
        conn = store.connect(self.sqlite_path)
        values = []
        try:
            reprice = Repricer(conn)
            for member, quote in moved:
                own = _unpack(member.released)
                try:
                    new = reprice(_unpack(member.base), quote, own)
                    patch = {key: value for key, value in new.items() if own.get(key) != value}
                    patch.update({key: None for key in own if key not in new})
                    shared = set(_unpack(member.shared))
                    # JSON round trip: exactly what export would have written, or the row is skipped
                    patch, assumed = json.loads(json.dumps(patch)), json.loads(json.dumps(
                        {key: value for key, value in patch.items() if key in shared}))
                except Exception:
                    continue
                values.append(dict(release_id=self.release_id, security_id=member.security_id, price_asof=quote.asof,
                                   priced_at=now, patch=patch, assumed_patch=assumed, **columns(new)))
                member.quote_price, member.quote_asof = quote.price, quote.asof
        finally:
            conn.close()
        if values:
            statement = insert(live_market).values(values)
            with self.engine.begin() as connection:
                connection.execute(statement.on_conflict_do_update(
                    constraint="pk_live_market", set_={name: statement.excluded[name] for name in (
                        "price_asof", "priced_at", "patch", "assumed_patch", "net_net", *MARKET_COLUMNS)}))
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
