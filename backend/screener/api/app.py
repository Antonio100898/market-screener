"""Layer 4: FastAPI wiring. Serialisation only; no business logic."""
from __future__ import annotations

import json
import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from .. import assumed_view, evidence, jobs, portfolio, profiles, store, sync
from . import auth
from ..automatic_ingestion import start_automatic_ingestion, stop_automatic_ingestion
from .company_query_api import router as company_query_router
from ..captured_metadata import latest_quarterly_from_submissions
from sqlalchemy import func, select
from ..postgres import company_snapshot, create_postgres_engine, release_company
from .research_api import router as research_router
from .research_run_api import router as research_run_router
from ..shared_companies import (
    AmbiguousCurrentTicker,
    SelectedCompany,
    SharedCompanyRepository,
)
from ..sources.edgar import EdgarClient
from ..sources.crypto import CoinbaseCryptoProvider


async def _owned_thread_call(function, *args):
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancellation = error
    return task.result(), cancellation


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    automatic, cancellation = await _owned_thread_call(start_automatic_ingestion)
    if cancellation is not None:
        await _owned_thread_call(stop_automatic_ingestion, automatic)
        raise cancellation
    legacy_started = False
    try:
        legacy_started = True
        jobs.start_hourly_quotes()
        yield
    finally:
        cleanups = [(stop_automatic_ingestion, (automatic,))]
        if legacy_started:
            cleanups.append((jobs.stop_hourly_quotes, ()))
        failure = None
        cancellation = None
        for function, args in cleanups:
            try:
                _, cancelled = await _owned_thread_call(function, *args)
                cancellation = cancelled or cancellation
            except BaseException as error:
                failure = failure or error
        if failure is not None:
            raise failure
        if cancellation is not None:
            raise cancellation


app = FastAPI(title="Market Screener", version="1.0", lifespan=_lifespan)
app.include_router(research_router)
app.include_router(research_run_router)
app.include_router(company_query_router)
# no-op unless SCREENER_TOKEN is set, which is how a tunnelled instance is run
app.middleware("http")(auth.require_token)
# The dashboard payload is one 35MB JSON document of mostly repeated keys; it
# compresses to about an eighth of that, and the UI downloads all of it on every
# first visit.
app.add_middleware(GZipMiddleware, minimum_size=1024)
_edgar = EdgarClient()
_crypto = CoinbaseCryptoProvider()


_QUARTERLY_TTL_SECONDS = 6 * 3600
_QUARTERLY_RETRY_SECONDS = 300   # a failed lookup is retried soon, not on every open
UNAVAILABLE = object()           # lookup failed: distinct from "no filing found"
_quarterly_cache: dict[str, tuple[float, object]] = {}


def _latest_quarterly_filing(cik: str):
    """Newest interim filing, None when there is none, UNAVAILABLE when SEC failed."""
    if not str(cik).isdigit():
        return None
    now = time.monotonic()
    cached = _quarterly_cache.get(cik)
    if cached is not None and now < cached[0]:
        return cached[1]
    try:
        submissions = _edgar.submissions(cik)
    except Exception:
        _quarterly_cache[cik] = (now + _QUARTERLY_RETRY_SECONDS, UNAVAILABLE)
        return UNAVAILABLE
    latest = latest_quarterly_from_submissions(cik, submissions)
    _quarterly_cache[cik] = (now + _QUARTERLY_TTL_SECONDS, latest)
    return latest


def _with_quarterly_filing(row: dict, filing) -> dict:
    """The detail omits the field when SEC could not be asked."""
    return row if filing is UNAVAILABLE else {**row, "latest_quarterly_filing": filing}


@lru_cache(maxsize=1)
def _shared_company_repository() -> SharedCompanyRepository:
    return SharedCompanyRepository(create_postgres_engine())


@app.get("/companies/{ticker}")
def shared_company(ticker: str):
    try:
        company = _shared_company_repository().current_by_ticker(ticker)
    except AmbiguousCurrentTicker as exc:
        raise HTTPException(500, str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "PostgreSQL company store unavailable") from exc
    if company is None:
        raise HTTPException(404, f"current company {ticker.upper()} not found")
    return _selected_company_dict(company)


STATIC = Path(__file__).parent.parent / "static"


class SyncRequest(BaseModel):
    command: str  # bootstrap | bulk | daily | derive | quotes | export
    days: int = 7


@app.post("/sync")
def sync_start(req: SyncRequest):
    """Kick off a load in the background. One at a time — a second heavy load
    while one runs only makes both slower and fights the SEC rate limiter."""
    started, message = jobs.start(req.command, days=req.days)
    if not started:
        raise HTTPException(409, message)
    return {"started": True, "command": req.command, "message": message}


@app.post("/sync/cancel")
def sync_cancel():
    """Stops at the next checkpoint; everything already committed is kept."""
    if not jobs.cancel():
        raise HTTPException(409, "no job is running")
    return {"cancelling": True}


@app.get("/sync/status")
def sync_status():
    return jobs.status()


class TrackRequest(BaseModel):
    cik: str
    note: str | None = None


@app.get("/tracked")
def tracked_list():
    conn = store.connect()
    try:
        return {"tracked": store.tracked(conn)}
    finally:
        conn.close()


@app.post("/tracked")
def tracked_add(req: TrackRequest):
    conn = store.connect()
    try:
        store.track(conn, req.cik, req.note)
        return {"tracked": True, "cik": req.cik}
    finally:
        conn.close()


@app.delete("/tracked/{cik}")
def tracked_remove(cik: str):
    conn = store.connect()
    try:
        if not store.untrack(conn, cik):
            raise HTTPException(404, f"{cik} is not tracked")
        return {"tracked": False, "cik": cik}
    finally:
        conn.close()


class PortfolioTradeRequest(BaseModel):
    cik: str
    side: Literal["BUY", "SELL"] = "BUY"
    quantity: Decimal
    price: Decimal
    fees: Decimal = Decimal("0")
    currency: str = "USD"
    executed_at: datetime
    broker: str | None = None
    account_label: str | None = None
    external_id: str | None = None
    note: str | None = None


class PortfolioAssetRequest(BaseModel):
    asset_type: Literal["BOND", "CRYPTO"]
    name: str
    symbol: str | None = None
    quantity: Decimal
    current_price: Decimal | None = None
    currency: str = "USD"
    note: str | None = None


class PortfolioCashRequest(BaseModel):
    amount: Decimal


@lru_cache(maxsize=2)
def _dashboard_payload_cached(path: str, modified_ns: int) -> dict:
    # `modified_ns` is deliberately part of the key: a completed export becomes
    # visible to portfolio P&L without restarting the API process.
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _dashboard_payload() -> dict:
    path = STATIC / "dashboard.json"
    if not path.exists():
        raise HTTPException(404, "dashboard.json not built — run: python -m screener.sync export")
    return _dashboard_payload_cached(str(path), path.stat().st_mtime_ns)


def _portfolio_rows(ciks) -> tuple[dict, dict[str, dict]]:
    """The active release's rows for these companies, live prices included (P-22), so the
    portfolio and the research table show one price; and the release they come from."""
    from ..company_query_schema import company_projection_live as view
    from ..postgres import active_data_release, data_release
    wanted = sorted({str(cik) for cik in ciks if cik})
    try:
        with _shared_company_repository().engine.connect() as connection:
            release = connection.execute(select(data_release.c.release_id, data_release.c.published_at).join(
                active_data_release, active_data_release.c.release_id == data_release.c.release_id)).one_or_none()
            if release is None:
                raise HTTPException(503, "no published company release")
            rows = [] if not wanted else connection.scalars(select(view.c.enriched_payload).where(
                view.c.release_id == release.release_id, view.c.enriched_payload["cik"].astext.in_(wanted))).all()
            engines = connection.scalar(select(func.max(company_snapshot.c.engine_revision)).join(
                release_company, release_company.c.snapshot_id == company_snapshot.c.snapshot_id).where(
                release_company.c.release_id == release.release_id))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "PostgreSQL company release unavailable") from exc
    meta = {"generated": release.published_at.isoformat(), "engine_version": engines, "release_id": release.release_id}
    return meta, {row["cik"]: row for row in rows}


# Each ratio's inputs, numerator first and denominator last, with the cell key
# that holds the input when the year's table stores it (None: not stored).
_PRICE = ("fiscal-year-end market price", "price")
_REVENUE = ("same-year revenue", "revenue")
_NET_INCOME = ("same-year net income", None)
_SHARES = ("same-year share count", ("bvps", "tbvps", "sps"))
_ANNUAL_RATIO_INPUTS = {
    "pe": (_PRICE, ("vintage trailing EPS", None)),
    "pe3": (_PRICE, ("three-year average EPS", None)),
    "pb": (_PRICE, ("common book value per share", "bvps")),
    "ptbv": (_PRICE, ("tangible book value per share", "tbvps")),
    "ps": (_PRICE, ("revenue per share", "sps")),
    "dividends_per_share": (("dividends per share as reported", "dividends_per_share"),),
    "current_ratio": (("same-year current assets", None),
                      ("same-year current liabilities", None)),
    "debt_to_equity": (("same-year combined debt", "combined_debt"),
                       ("same-year common equity", "common_equity")),
    "working_capital_to_debt": (
        ("same-year current assets", None), ("same-year current liabilities", None),
        ("same-year combined debt", "combined_debt")),
    "award_pct": (("same-year equity-award count", None), _SHARES),
    "revenue": (_REVENUE,),
    "gross_margin": (("same-year gross profit", None), _REVENUE),
    "net_margin": (_NET_INCOME, _REVENUE),
    "operating_margin": (("same-year operating income", None), _REVENUE),
    "return_on_book": (_NET_INCOME, ("ending common equity", "common_equity")),
    "return_on_equity": (_NET_INCOME, ("average common equity", "average_common_equity")),
    "return_on_net_tangible_assets": (
        _NET_INCOME, ("net tangible assets", "net_tangible_assets")),
}


def _stored(cell: dict, keys) -> bool | None:
    """Whether the year's table holds this input; None when it never stores it."""
    if keys is None:
        return None
    keys = (keys,) if isinstance(keys, str) else keys
    return any(cell.get(key) is not None for key in keys)


def _positive(cell: dict, key: str) -> bool:
    value = cell.get(key)
    return isinstance(value, (int, float)) and value > 0


def _fill_assumed_ratio_gaps(row: dict) -> dict[str, list[str]]:
    """Remove ratio-table dashes in explicit assumption mode.

    Missing revenue becomes zero. Missing awards become a zero percentage only
    against a known share count, and missing debt a zero D/E only against
    positive equity. Any other missing ratio is marked N/M with the inputs that
    are actually absent. Returns the keys filled with 0, by fiscal year.
    """
    filled: dict[str, list[str]] = {}
    cells = (row.get("annual_ratios") or {}).values()
    # a ratio no year carries has no yearly history at all: blank, not N/M
    recorded = {key for cell in cells for key in _ANNUAL_RATIO_INPUTS if cell.get(key) is not None}
    for year, cell in sorted((row.get("annual_ratios") or {}).items()):
        reported = dict(cell)  # inputs as filed, before this loop fills any
        for key, inputs in _ANNUAL_RATIO_INPUTS.items():
            if cell.get(key) is not None or cell.get(f"{key}_undefined") is not None:
                continue
            # a debt figure normalize rejected was reported, not absent: never zero
            if key == "debt_to_equity" and reported.get("combined_debt_rejected"):
                cell[f"{key}_undefined"] = (
                    f"debt to equity could not be measured for FY{year}: the reported "
                    f"combined debt was rejected ({reported['combined_debt_rejected']}), "
                    "so the table displays N/M")
                continue
            zero_fill = (
                key == "revenue"
                or (key == "award_pct" and _stored(reported, _SHARES[1]))
                or (key == "debt_to_equity" and not _stored(reported, "combined_debt")
                    and _positive(reported, "common_equity")))
            if key not in recorded and not zero_fill and key != "award_pct":
                continue
            # no stored price for that year end: the ratio is unpriced, not undefined
            if inputs[0] is _PRICE and cell.get("price") is None:
                continue
            if zero_fill:
                cell[key] = 0.0
                filled.setdefault(str(year), []).append(key)
            else:
                cell[f"{key}_undefined"] = _not_measurable(key, inputs, reported, year)
    return filled


def _not_measurable(key: str, inputs, cell: dict, year) -> str:
    name = key.replace("_", " ")
    absent = [label for label, keys in inputs if _stored(cell, keys) is False]
    unknown = [label for label, keys in inputs if _stored(cell, keys) is None]
    if absent:
        reason = f"{', '.join(absent)} was not reported/available"
        if inputs[-1][0] in absent:
            reason += "; assuming 0 would leave a zero denominator"
    elif unknown:
        reason = (f"{', '.join(unknown)} was not reported/available or failed "
                  "a validity check")
    else:
        reason = "its inputs were present but failed a validity check"
    return f"{name} could not be measured for FY{year}: {reason}, so the table displays N/M"


# Which displayed figure each snapshot assumption zeroes. "debt" covers whichever
# of the two buckets was unreported; the other may still be a filed figure.
_ASSUMED_FIELDS = (
    ("long_term_debt", {"debt"}),
    ("short_term_debt", {"debt", "short_term_debt"}),
    ("goodwill", {"goodwill"}),
    ("intangibles", {"intangibles"}),
)


def _assumed_fields(row: dict) -> list[str]:
    """Row fields whose value is an assumed 0: assumed, and with no filed source."""
    assumed = set(row.get("assumptions") or ())
    sources = row.get("sources") or {}
    return [field for field, tokens in _ASSUMED_FIELDS
            if assumed & tokens and field not in sources]


# Strict, filing-only multiples: assumed zeros never reach a price ratio.
_STRICT_KEYS = ("pe", "ptbv")


@app.get("/company/{ticker}/dashboard")
def company_dashboard(ticker: str):
    """Rebuild one displayed row with absent figures assumed zero.

    The static universe remains strict: missing evidence is missing. The detail
    panel shows this per-company view instead, where a zero substitution fills
    the ratio history and an impossible ratio reads N/M. It reads the same cached
    filing bundle as derive and prices it the same way as the export.
    """
    wanted = ticker.upper()
    base = next(
        (row for row in _dashboard_payload().get("rows", [])
         if str(row.get("ticker", "")).upper() == wanted),
        None,
    )
    if base is None:
        raise HTTPException(404, f"{wanted} is not in the current dashboard")
    latest_quarterly_filing = _latest_quarterly_filing(base["cik"])
    conn = store.connect()
    try:
        shipped = assumed_view.assumed_row(conn, base, client=_edgar, captured_fx=False)
    finally:
        conn.close()
    # the strict shipped row is the panel's fallback
    return _with_quarterly_filing(base if shipped is None else shipped, latest_quarterly_filing)


def _portfolio_response(conn, selected: dict) -> dict:
    trades = store.portfolio_trades(conn, selected["id"])
    _, rows = _portfolio_rows(trade["cik"] for trade in trades)
    try:
        result = portfolio.build_portfolio(
            selected,
            trades,
            rows,
            _portfolio_assets_with_crypto_quotes(conn, selected),
            store.portfolio_cash(conn, selected["id"]),
        )
        # Portfolio and Research deliberately share this one immutable snapshot.
        # Universe refresh replaces it atomically once all quotes are ready.
        result["quote_refresh"] = None
        return result
    except portfolio.PortfolioError as exc:
        raise HTTPException(409, str(exc))


@app.get("/portfolio")
def portfolio_default():
    conn = store.connect()
    try:
        selected = store.ensure_portfolio(conn)
        return _portfolio_response(conn, selected)
    finally:
        conn.close()


@app.post("/portfolio/{portfolio_id}/trades")
def portfolio_trade_add(portfolio_id: int, req: PortfolioTradeRequest):
    if req.executed_at.tzinfo is None or req.executed_at.utcoffset() is None:
        raise HTTPException(422, "execution time must include a timezone")
    try:
        quantity = portfolio.decimal_value(req.quantity, "quantity", positive=True)
        price = portfolio.decimal_value(req.price, "price", positive=True)
        fees = portfolio.decimal_value(req.fees, "fees", nonnegative=True)
    except portfolio.PortfolioError as exc:
        raise HTTPException(422, str(exc))

    currency = req.currency.strip().upper()
    dashboard, rows = _portfolio_rows([req.cik])
    row = rows.get(req.cik)
    if row is None:
        raise HTTPException(404, f"CIK {req.cik} is not in the current data release")
    conn = store.connect()
    try:
        selected = store.portfolio_by_id(conn, portfolio_id)
        if selected is None:
            raise HTTPException(404, f"portfolio {portfolio_id} not found")
        if currency != selected["base_currency"]:
            raise HTTPException(
                422,
                f"{selected['name']} is a {selected['base_currency']} portfolio; "
                "FX conversion is not implemented, so another currency cannot be totalled safely",
            )
        quote_currency = sync._quote_currency(row)
        if currency != quote_currency:
            raise HTTPException(
                422,
                f"{row['ticker']} is quoted in {quote_currency}; a {currency} fill cannot "
                "be compared with its quotes. FX conversion is not implemented",
            )
        existing = store.portfolio_trades(conn, portfolio_id)
        snapshot = portfolio.decision_snapshot(dashboard, row, price)
        candidate = {
            # after every saved trade at the same instant
            "id": max((trade["id"] for trade in existing), default=0) + 1,
            "portfolio_id": portfolio_id,
            "cik": req.cik,
            "ticker": row["ticker"],
            "side": req.side,
            "quantity": portfolio.canonical_decimal(quantity),
            "price": portfolio.canonical_decimal(price),
            "fees": portfolio.canonical_decimal(fees),
            "currency": currency,
            "executed_at": req.executed_at.isoformat(),
            "broker": req.broker,
            "account_label": req.account_label,
            "external_id": req.external_id,
            "note": req.note,
            "decision_snapshot": snapshot,
            "created_at": datetime.now(req.executed_at.tzinfo).isoformat(),
        }
        if req.side == "SELL":
            try:
                portfolio.build_portfolio(selected, existing + [candidate], rows)
            except portfolio.PortfolioError as exc:
                raise HTTPException(409, str(exc))
        try:
            trade = store.add_portfolio_trade(
                conn,
                portfolio_id=portfolio_id,
                cik=req.cik,
                ticker=row["ticker"],
                side=req.side,
                quantity=portfolio.canonical_decimal(quantity),
                price=portfolio.canonical_decimal(price),
                fees=portfolio.canonical_decimal(fees),
                currency=currency,
                executed_at=req.executed_at.isoformat(),
                broker=req.broker,
                account_label=req.account_label,
                external_id=req.external_id,
                note=req.note,
                decision_snapshot=snapshot,
            )
        except sqlite3.IntegrityError as exc:
            if req.external_id:
                raise HTTPException(409, f"execution {req.external_id!r} was already imported")
            raise HTTPException(409, f"trade could not be saved: {exc}")
        return {"trade": trade, "portfolio": _portfolio_response(conn, selected)}
    finally:
        conn.close()


@app.delete("/portfolio/{portfolio_id}/trades/{trade_id}")
def portfolio_trade_remove(portfolio_id: int, trade_id: int):
    conn = store.connect()
    try:
        selected = store.portfolio_by_id(conn, portfolio_id)
        if selected is None:
            raise HTTPException(404, f"portfolio {portfolio_id} not found")
        trades = store.portfolio_trades(conn, portfolio_id)
        if not any(trade["id"] == trade_id for trade in trades):
            raise HTTPException(404, f"trade {trade_id} not found")
        remaining = [trade for trade in trades if trade["id"] != trade_id]
        _, rows = _portfolio_rows(trade["cik"] for trade in remaining)
        try:
            portfolio.build_portfolio(selected, remaining, rows)
        except portfolio.PortfolioError as exc:
            raise HTTPException(409, f"cannot remove this trade: {exc}")
        store.delete_portfolio_trade(conn, portfolio_id, trade_id)
        return {"deleted": True, "trade_id": trade_id,
                "portfolio": _portfolio_response(conn, selected)}
    finally:
        conn.close()


def _crypto_products(currency: str) -> list[dict]:
    products = _crypto.products(currency)
    if products is None:
        raise HTTPException(502, "Coinbase crypto ticker catalogue is temporarily unavailable")
    return products


def _crypto_product(product_id: str, currency: str) -> dict | None:
    requested = product_id.strip().upper()
    if "-" not in requested:
        requested = f"{requested}-{currency}"
    return next((product for product in _crypto_products(currency)
                 if product["id"] == requested), None)


def _crypto_quote_payload(product: dict) -> dict:
    quote = _crypto.quote(product["id"])
    if quote is None:
        raise HTTPException(
            502, f"live Coinbase quote unavailable for {product['id']}")
    return {
        "product_id": quote.product_id,
        "symbol": product["symbol"],
        "name": product["name"],
        "price": float(quote.price),
        "currency": product["quote_currency"],
        "asof": quote.asof.isoformat(),
        "source": quote.source,
    }


@app.get("/crypto/products")
def crypto_products(currency: str = "USD"):
    currency = currency.strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise HTTPException(422, "currency must be a three-letter code")
    return {"currency": currency, "products": _crypto_products(currency)}


@app.get("/crypto/quote/{product_id}")
def crypto_quote(product_id: str, currency: str = "USD"):
    currency = currency.strip().upper()
    product = _crypto_product(product_id, currency)
    if product is None:
        raise HTTPException(404, f"active Coinbase market {product_id!r} not found")
    return _crypto_quote_payload(product)


def _portfolio_assets_with_crypto_quotes(conn, selected: dict) -> list[dict]:
    assets = store.portfolio_assets(conn, selected["id"])
    for asset in assets:
        if asset["asset_type"] != "CRYPTO":
            asset.update({
                "price_live": False,
                "price_source": "manual",
                "price_asof": asset["updated_at"],
            })
            continue
        product_id = (asset.get("symbol") or "").strip().upper()
        if "-" not in product_id and product_id:
            product_id = f"{product_id}-{selected['base_currency']}"
        quote = _crypto.quote(product_id) if product_id else None
        live = quote is not None
        quote = quote or (_crypto.cached_quote(product_id) if product_id else None)
        if quote is not None:
            asset["current_price"] = portfolio.canonical_decimal(quote.price)
            asset.update({
                "symbol": quote.product_id,
                "price_live": live,
                "price_source": quote.source,
                "price_asof": quote.asof.isoformat(),
            })
        else:
            asset.update({
                "price_live": False,
                "price_source": "saved",
                "price_asof": asset["updated_at"],
            })
        if not live:
            asset["quote_refresh_warning"] = {
                "kind": "CRYPTO_QUOTE_REFRESH_FAILED",
                "note": "Coinbase quote unavailable; the last saved or cached price remains in use",
            }
    return assets


def _portfolio_asset_fields(req: PortfolioAssetRequest, selected: dict) -> dict:
    name = req.name.strip()
    symbol = req.symbol.strip().upper() if req.symbol and req.symbol.strip() else None
    note = req.note.strip() if req.note and req.note.strip() else None
    currency = req.currency.strip().upper()
    if not name:
        raise HTTPException(422, "asset name is required")
    if len(name) > 160:
        raise HTTPException(422, "asset name must be 160 characters or fewer")
    if symbol and len(symbol) > 32:
        raise HTTPException(422, "asset symbol or identifier must be 32 characters or fewer")
    if currency != selected["base_currency"]:
        raise HTTPException(
            422,
            f"{selected['name']} is a {selected['base_currency']} portfolio; "
            "holdings must be entered in the portfolio currency",
        )
    try:
        quantity = portfolio.decimal_value(req.quantity, "quantity", positive=True)
    except portfolio.PortfolioError as exc:
        raise HTTPException(422, str(exc))
    if req.asset_type == "CRYPTO":
        if symbol is None:
            raise HTTPException(422, "crypto ticker is required")
        product = _crypto_product(symbol, currency)
        if product is None:
            raise HTTPException(422, f"{symbol!r} is not an active Coinbase {currency} market")
        quote = _crypto.quote(product["id"])
        if quote is None:
            raise HTTPException(502, f"live Coinbase quote unavailable for {product['id']}")
        symbol = product["id"]
        current_price = portfolio.decimal_value(
            quote.price, "current price", positive=True)
    else:
        try:
            current_price = portfolio.decimal_value(
                req.current_price, "current price", nonnegative=True)
        except portfolio.PortfolioError as exc:
            raise HTTPException(422, str(exc))
    return {
        "asset_type": req.asset_type,
        "symbol": symbol,
        "name": name,
        "quantity": portfolio.canonical_decimal(quantity),
        "current_price": portfolio.canonical_decimal(current_price),
        "currency": currency,
        "note": note,
    }


@app.post("/portfolio/{portfolio_id}/assets")
def portfolio_asset_add(portfolio_id: int, req: PortfolioAssetRequest):
    conn = store.connect()
    try:
        selected = store.portfolio_by_id(conn, portfolio_id)
        if selected is None:
            raise HTTPException(404, f"portfolio {portfolio_id} not found")
        asset = store.add_portfolio_asset(
            conn, portfolio_id=portfolio_id, **_portfolio_asset_fields(req, selected))
        return {"asset": asset, "portfolio": _portfolio_response(conn, selected)}
    finally:
        conn.close()


@app.put("/portfolio/{portfolio_id}/assets/{asset_id}")
def portfolio_asset_update(portfolio_id: int, asset_id: int,
                           req: PortfolioAssetRequest):
    conn = store.connect()
    try:
        selected = store.portfolio_by_id(conn, portfolio_id)
        if selected is None:
            raise HTTPException(404, f"portfolio {portfolio_id} not found")
        asset = store.update_portfolio_asset(
            conn, portfolio_id=portfolio_id, asset_id=asset_id,
            **_portfolio_asset_fields(req, selected))
        if asset is None:
            raise HTTPException(404, f"portfolio asset {asset_id} not found")
        return {"asset": asset, "portfolio": _portfolio_response(conn, selected)}
    finally:
        conn.close()


@app.delete("/portfolio/{portfolio_id}/assets/{asset_id}")
def portfolio_asset_remove(portfolio_id: int, asset_id: int):
    conn = store.connect()
    try:
        selected = store.portfolio_by_id(conn, portfolio_id)
        if selected is None:
            raise HTTPException(404, f"portfolio {portfolio_id} not found")
        if not store.delete_portfolio_asset(conn, portfolio_id, asset_id):
            raise HTTPException(404, f"portfolio asset {asset_id} not found")
        return {"deleted": True, "asset_id": asset_id,
                "portfolio": _portfolio_response(conn, selected)}
    finally:
        conn.close()


@app.put("/portfolio/{portfolio_id}/cash")
def portfolio_cash_set(portfolio_id: int, req: PortfolioCashRequest):
    try:
        amount = portfolio.decimal_value(req.amount, "liquid cash", nonnegative=True)
    except portfolio.PortfolioError as exc:
        raise HTTPException(422, str(exc))
    conn = store.connect()
    try:
        selected = store.portfolio_by_id(conn, portfolio_id)
        if selected is None:
            raise HTTPException(404, f"portfolio {portfolio_id} not found")
        cash = store.set_portfolio_cash(
            conn, portfolio_id, portfolio.canonical_decimal(amount))
        return {"cash": cash, "portfolio": _portfolio_response(conn, selected)}
    finally:
        conn.close()


@app.get("/dashboard.json")
def dashboard():
    """The whole universe in one payload — the UI fetches it once and filters locally."""
    path = STATIC / "dashboard.json"
    if not path.exists():
        raise HTTPException(404, "dashboard.json not built — run: python -m screener.sync export")
    return FileResponse(path, media_type="application/json")


@app.get("/config")
def config():
    """Lets the UI know whether it must ask for a token before offering write actions."""
    return {"write_protected": auth.token() is not None}


@app.get("/health")
def health():
    try:
        resp = httpx.head(
            "https://data.sec.gov/", timeout=5.0, headers={"User-Agent": _edgar.user_agent}
        )
        edgar_ok = resp.status_code < 500
    except httpx.HTTPError:
        edgar_ok = False
    return {"status": "ok" if edgar_ok else "degraded", "edgar_reachable": edgar_ok}


def _selected_company_dict(company: SelectedCompany) -> dict:
    snapshot = company.snapshot
    return {
        "canonical_payload": snapshot.canonical_payload,
        "revision": {
            "snapshot_id": snapshot.snapshot_id,
            "engine_revision": snapshot.engine_revision,
            "payload_sha256": snapshot.payload_sha256,
            "snapshot_sha256": snapshot.snapshot_sha256,
            "created_at": snapshot.created_at.isoformat(),
        },
        "issuer": {
            "source_system": company.issuer_source,
            "source_identifier": company.issuer_identifier,
        },
        "security": {
            "security_identifier": company.security_identifier,
            "ticker": snapshot.ticker,
            "exchange_code": snapshot.exchange_code,
            "quote_currency": snapshot.quote_currency,
            "security_title": snapshot.security_title,
            "source_accession": snapshot.source_accession,
            "security_basis": snapshot.security_basis,
            "receipt_ratio": (
                format(snapshot.receipt_ratio.normalize(), "f")
                if snapshot.receipt_ratio is not None
                else None
            ),
        },
        "artifacts": [
            {
                "role": artifact.role,
                "content_sha256": artifact.content_sha256,
            }
            for artifact in company.artifacts
        ],
    }


# Mounted last so it never shadows the API routes above.
if (STATIC / "ui").exists():
    app.mount("/", StaticFiles(directory=STATIC / "ui", html=True), name="ui")
