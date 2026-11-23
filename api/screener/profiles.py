"""Applicability profile and filing questions for each dashboard row.

The profile is a cautious reading of the SIC sector: operating business,
utility, financial structure, shell, or one that needs manual review.
"""
from __future__ import annotations


PROFILE_OPERATING = "OPERATING"
PROFILE_UTILITY = "UTILITY"
PROFILE_FINANCIAL = "FINANCIAL"
PROFILE_SPECIAL = "SPECIAL"
PROFILE_REVIEW = "REVIEW"

def profile_for(sector: str | None) -> str:
    """Return a cautious Graham applicability profile from the existing SIC sector."""
    if sector == "Utilities":
        return PROFILE_UTILITY
    if sector in {"Financials", "Real estate"}:
        return PROFILE_FINANCIAL
    if sector == "Shell & blank-check":
        return PROFILE_SPECIAL
    if sector in (None, "", "Other"):
        return PROFILE_REVIEW
    return PROFILE_OPERATING


def prose_gaps(row: dict) -> list[dict]:
    """What this company's filings settle and its XBRL does not.

    Every other figure on this page comes from a tagged fact with an accession
    behind it. These are the places where the answer exists only as a sentence in
    a document — a cover page, the body of an 8-K — so instead of guessing, the
    screen states the question, names the figures it would change, and points at
    the filing to read. A number that might be wrong is worse than a number marked
    unverifiable, and the reader is the one who can open the document.
    """
    gaps: list[dict] = []
    latest_filing = ((row.get("sources") or {}).get("eps") or {}).get("accn")
    code, _, name = (row.get("incorporation") or "").partition("|")
    foreign = bool(code) and any(ch.isdigit() for ch in code)
    shares, cover = row.get("shares"), row.get("cover_shares")
    split = bool(shares and cover and max(shares, cover) / min(shares, cover) > 1.5)

    # Whether a tagged conversion is still to come or already inside the count is
    # the one question a cover page cannot settle, so it is asked before the
    # receipt shortcut below rather than after it.
    conversion = next((n for n in (row.get("context_notes") or ())
                       if n.get("kind") == "Convertible preferred"), None)
    if conversion:
        # The share-class axis in the quarterly datasets settles whether any preferred
        # is left; what it cannot settle is what the conversion figure counts.
        live = "still outstanding" in conversion["text"]
        gaps.append({
            "what": ("How many common shares the outstanding preferred actually becomes — "
                     "the tagged figure may be that total or a ceiling nobody reaches"
                     if live else
                     "Whether the convertible preferred has already converted — its shares "
                     "then sit inside the common count — or still stands ahead of the "
                     "common with the right to convert"),
            "affects": "The share count, and with it EPS, book value per share, market cap "
                       "and every criterion struck per share",
            "where": ("The capitalisation note of the latest annual report, which states the "
                      "conversion ratio" if live else
                      "The capitalisation note and the equity statement of the latest annual "
                      "report; the preferred is filed under a share-class axis, which is why "
                      "the count cannot answer this"),
            "accn": latest_filing,
        })

    # A cover that has been read answers both questions below — the class the
    # symbol belongs to is named, and any ratio has already been applied here.
    if (row.get("receipt") or {}).get("title"):
        return gaps

    if foreign and row.get("security_basis") != "PRIMARY_ORDINARY_SHARE":
        gaps.append({
            "what": "Whether the listed security is a depositary receipt, and how many "
                    "ordinary shares one receipt stands for"
                    + (f" — the cover count and the statement count are "
                       f"{max(shares, cover) / min(shares, cover):.1f}x apart, which is what "
                       "a ratio looks like" if split else ""),
            "affects": "Market cap, P/E, P/B, P/NCAV — all four divide by the share count "
                       "while the price belongs to the receipt",
            "where": f"Cover page of the latest 10-K, \u201cTitle of each class\u201d "
                     f"(incorporated in {name or code})",
            "accn": latest_filing,
        })
    elif split:
        gaps.append({
            "what": "Which share class the ticker represents: the cover page states "
                    f"{cover / 1e6:,.1f}M shares and the statements count {shares / 1e6:,.1f}M",
            "affects": "Market cap and every per-share figure",
            "where": "Cover page of the latest 10-K",
            "accn": latest_filing,
        })

    if row.get("listed") not in {"y", "external"}:
        gaps.append({
            "what": "Whether this symbol is still tradable. SEC's ticker file no longer "
                    "assigns it to this company — the equity may have been delisted, "
                    "deregistered or moved to a successor entity, while the company goes on "
                    "filing",
            "affects": "The price, and therefore P/E, P/TBV, P/NCAV, market cap and the "
                       "dividend yield — all of them rest on a quote that may belong to "
                       "another security or to none",
            "where": "The company's filing index — a Form 25 or Form 15 settles it",
            "accn": None,
        })

    return gaps


def enrich(row: dict) -> dict:
    """The applicability profile and the open filing questions for one row."""
    return {
        "graham_profile": profile_for(row.get("sector")),
        # what the reader must open a filing to settle; marked on the table row,
        # so a missing answer is visible before it is needed
        "prose_gaps": prose_gaps(row),
    }
