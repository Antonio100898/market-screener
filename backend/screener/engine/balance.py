"""Balance-sheet readings shared by derive and export. Pure functions."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from .models import Fact, FinancialSnapshot
from .normalize import _STALE_DAYS

# A live price divided by long-dead earnings is not a valuation. Dormant filers
# keep their ticker and their last figures forever, so the price's own timestamp
# is compared against the newest fundamentals.
STALE_FOR_PRICING_DAYS = 450  # an annual-only filer legitimately lags ~15 months


def oldest_end(facts) -> date | None:
    """The oldest balance-sheet date any input rests on, pieces of a sum included.

    A summed figure's own period end is its newest piece; ORIX's long-term debt
    is dated 2026 while its secured half was last filed for 2021."""
    ends = [p.period_end for f in facts if f is not None
            for p in (f.provenance, *f.provenance.components) if p.period_end]
    return min(ends, default=None)


def stale_input(s: FinancialSnapshot, facts) -> str | None:
    """Why the inputs cannot describe this balance sheet, or None."""
    oldest = oldest_end(facts)
    if s.balance_sheet_date is None or oldest is None:
        return None
    days = (s.balance_sheet_date - oldest).days
    if days <= _STALE_DAYS:
        return None
    return (f"an input is dated {oldest}, {days} days before the {s.balance_sheet_date} "
            "balance sheet; a stale fact is a missing fact")


def _book_base(s: FinancialSnapshot) -> tuple[Fact | None, ...]:
    """The equity side of tangible book: the filer's qualified common equity when
    the filing requires it, otherwise assets and liabilities."""
    if getattr(s, "common_equity_required", False):
        return (s.common_equity,)
    return (s.total_assets, s.total_liabilities)


def tangible_book_inputs(s: FinancialSnapshot) -> tuple[Fact, ...]:
    """Every fact tangible book value per share rests on."""
    senior = (() if getattr(s, "common_equity_required", False) else
              (s.preferred_stock, s.noncontrolling_interest, s.temporary_equity))
    return tuple(f for f in (*_book_base(s), s.goodwill, s.intangibles,
                             s.shares_outstanding, *senior)
                 if f is not None)


def tangible_book_refusal(s: FinancialSnapshot) -> str | None:
    """Why tangible book cannot be priced even with every input present, or None.

    Missing inputs are not a refusal: they leave tangible book unknown."""
    if any(f is None for f in (*_book_base(s), s.goodwill,
                               s.intangibles, s.shares_outstanding)):
        return None
    if s.shares_outstanding.value <= 0:
        return "non-positive shares outstanding"
    return stale_input(s, tangible_book_inputs(s))


def settled_debt(s: FinancialSnapshot) -> tuple[Decimal | None, tuple[Fact, ...], list[str]]:
    """The company's borrowings as this product reads them, with what is missing.

    The detail panel adds this figure to the market value of the common to say
    what the whole enterprise costs, and divides it by equity for D/E. Returns
    None where the evidence does not settle it, never zero.
    """
    if unavailable := getattr(s, "debt_unavailable", ()):
        # a reported debt line that could not be read is unknown, not absent
        inputs = tuple(f for f in (s.total_debt, s.long_term_debt, s.short_term_debt) if f is not None)
        return None, inputs, [f"{item.canonical_tag}: {item.reason}" for item in unavailable]
    if s.total_debt is not None:
        # already the company's own total by meaning; see normalize._total_debt
        return s.total_debt.value, (s.total_debt,), []
    named = {"long-term debt": s.long_term_debt, "short-term debt": s.short_term_debt}
    inputs = tuple(f for f in named.values() if f is not None)
    missing = [k for k, f in named.items() if f is None]
    allowed_missing = {
        "long-term debt": "debt" in s.assumed_zero,
        "short-term debt": bool(
            {"debt", "short_term_debt"} & s.assumed_zero),
    }
    if any(not allowed_missing[name] for name in missing):
        return None, inputs, missing
    return sum((f.value for f in named.values() if f is not None), Decimal(0)), inputs, missing
