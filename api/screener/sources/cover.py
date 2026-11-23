"""Layer 1: the cover page of a filing, which Company Facts cannot express.

Two facts on every cover decide what a price means, and neither survives the
Company Facts API — one because it is dimension-qualified, both because they are
text:

    dei:Security12bTitle   "American Depositary Shares, each representing 10
                            Ordinary Shares, par value $0.000006 per share"
    dei:TradingSymbol      "ZLAB"

They sit under a share-class axis, so the symbol is attached to *one* class. That
is the only deterministic answer to the question every per-share figure depends
on: which security does this ticker price? For a depositary receipt it also
carries the ratio between the receipt and the ordinary shares the statements
count — the number that makes a market capitalisation right or ten times too
large.

The rendered cover (SEC's R1 report) is read rather than the raw instance: it is
one small request per filing, carries the same tagged values, and needs no XBRL
toolchain.
"""
from __future__ import annotations

import html
import re
from decimal import Decimal

R_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accn}/R{n}.htm"
# a cover is one of the first few rendered reports; beyond that come statements
COVER_REPORTS = (1, 2, 3)

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_SCALES = {"hundred": 100, "thousand": 1000}
_DENOMINATORS = {
    "half": 2, "halves": 2, "third": 3, "quarter": 4, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "twentieth": 20,
    "fiftieth": 50, "hundredth": 100, "thousandth": 1000,
}
# The sentence that states a receipt's ratio: "each [ADS] representing <quantity>
# [of one] <ordinary/common/class> share(s)". The quantity is read strictly by
# `_quantity`; anything it cannot read gives no ratio.
_RATIO = re.compile(
    r"(?:each\s+(?:\w+\s+){0,3}?|(?:one|an?)\s+(?:american\s+)?depositary\s+share\s+)"
    r"repr\w*\s+(?:the\s+right\s+to\s+\w+\s+)?"
    r"(?P<qty>[\w,./()\- ]{1,60}?)\s+"
    r"(?:of\s+(?:one|an?|1)\s+)?"
    r"(?:(?:class|series)\s+\w+\s+)?(?:(?:ordinary|common)\s+)?shares?\b",
    re.I,
)
_NOT_A_SHARE_RECEIPT = re.compile(
    r"\b(?:preferred|preference|warrants?|notes?|bonds?|debentures?|debt)\b", re.I)
_DIGITS = re.compile(r"\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?")


def _cardinal(words: list[str]) -> int | None:
    """A whole number spelled in English words ("two hundred fifty"), or None."""
    total, current, seen = 0, 0, False
    for word in words:
        if word == "and" and seen:
            continue
        if word in _UNITS:
            rest = current % 100
            # a unit follows only a bare tens word: "twenty-five", not "twenty ten"
            if rest and (rest < 20 or rest % 10 or _UNITS[word] >= 10):
                return None
            current += _UNITS[word]
        elif word in _TENS:
            if current % 100:
                return None
            current += _TENS[word]
        elif word in _SCALES:
            if not current:
                return None
            if word == "hundred":
                if current >= 100:
                    return None
                current *= 100
            else:
                if total:
                    return None
                total, current = current * 1000, 0
        else:
            return None
        seen = True
    return total + current if seen else None


def _number(text: str) -> Decimal | None:
    """Digits ("2,000", "0.5", "1/10", "1/1,000th") or words ("one-half", "twenty")."""
    text = text.strip()
    if _DIGITS.fullmatch(text):
        return Decimal(text.replace(",", ""))
    fraction = re.fullmatch(rf"({_DIGITS.pattern})\s*/\s*({_DIGITS.pattern})(?:st|nd|rd|th)?",
                            text)
    if fraction:
        numerator, denominator = (Decimal(part.replace(",", "")) for part in fraction.groups())
        return numerator / denominator if denominator else None
    words = re.split(r"[\s-]+", text.lower())
    last = words[-1]
    plural = last[:-1] if last.endswith("s") and last[:-1] in _DENOMINATORS else last
    if len(words) > 1 and plural in _DENOMINATORS:
        numerator = _cardinal(words[:-1])
        return Decimal(numerator) / _DENOMINATORS[plural] if numerator else None
    whole = _cardinal(words)
    return Decimal(whole) if whole is not None else None


def _quantity(text: str) -> Decimal | None:
    """The quantity of a ratio sentence; "ten (10)" must agree with itself."""
    spelled = re.fullmatch(r"(.+?)\s*\(\s*([^()]+?)\s*\)", text.strip())
    if spelled:
        words, digits = _number(spelled.group(1)), _number(spelled.group(2))
        value = words if words is not None and words == digits else None
    else:
        value = _number(text)
    return value if value is not None and value > 0 else None
_DEPOSITARY_SECURITY = re.compile(
    r"\b(?:american\s+)?deposit(?:ary|ory)\b|\b(?:ADS|ADR)s?\b", re.I,
)
_NONCOMMON_SECURITY = re.compile(
    r"\b(?:preferred|preference|warrant|right|note|bond|debenture|debt|ETNs?)\b", re.I,
)
_COMMON_EQUITY = re.compile(
    r"\b(?:common|ordinary|voting)\b|\b(?:limited\s+partner|partnership\s+interest)\b|"
    r"\btrust\s+units?\b|\bunits?\s+representing\b|"
    r"^(?:(?:class\s+)?[A-Z]\s+)?shares?\b", re.I,
)


def text_of(document: str) -> str:
    """The rendered report as one line of readable text."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", document)))


def _table_securities(document: str) -> list[dict]:
    """Pair title and symbol values without flattening their table boundaries.

    SEC rendered covers do not use one stable row order.  Many put title before
    symbol, Toyota puts symbol before title, and OACC puts exchange between them.
    Flattening the whole report lets a title consume facts from the following
    share-class block.  At the cell level the label/value relationship is
    unambiguous, including covers that put several classes in parallel columns.
    """
    out: list[dict] = []
    for table in re.findall(r"<table\b[^>]*>(.*?)</table\s*>", document,
                            flags=re.I | re.S):
        titles: list[str] | None = None
        symbols: list[str] | None = None
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr\s*>", table,
                              flags=re.I | re.S):
            cells = [text_of(cell).strip(" |\xa0") for cell in re.findall(
                r"<t[dh]\b[^>]*>(.*?)</t[dh]\s*>", row, flags=re.I | re.S
            )]
            if len(cells) < 2:
                continue
            label = cells[0]
            values = [value for value in cells[1:] if value]
            if re.search(r"(?:Title of (?:12\(b\) Security|each class)|Security12bTitle)",
                         label, re.I):
                titles = values
            elif re.search(r"Trading Symbol\(?s?\)?", label, re.I):
                symbols = values
            if titles is not None and symbols is not None:
                if len(titles) == len(symbols):
                    out.extend(
                        {"title": title, "symbol": symbol}
                        for title, symbol in zip(titles, symbols)
                        if title and symbol
                    )
                titles = None
                symbols = None
    return unique_securities(out)


def securities(document: str) -> list[dict]:
    """Every registered class the cover names, with the symbol attached to it.

    The rendered cover repeats one block per class, so title and symbol pair by
    position: the symbol that follows a title belongs to that title.
    """
    table_rows = _table_securities(document)
    if table_rows:
        return table_rows

    flat = text_of(document)
    out: list[dict] = []
    # Filers label the same two elements either way: "Title of 12(b) Security"
    # with "Trading Symbol", or "Title of each class" with "Trading Symbol(s)".
    # Onconova uses the second pair, and its title carries the 13:1 ratio that
    # nothing in Company Facts can express.
    # Exchange-rendered preferred symbols may contain spaces ("GLP pr B"). A
    # token-only capture truncated that to GLP, so the preferred row overwrote the
    # real GLP common-unit row in storage. The exchange-name cell is the reliable
    # right boundary; retain a narrow fallback below for older covers without it.
    block = re.compile(
        r"(?:Title of (?:12\(b\) Security|each class)|Security12bTitle)\s*(.+?)\s*"
        r"Trading Symbol\(?s?\)?\s*(.+?)\s*"
        r"(?:Security Exchange Name|Name of each exchange)", re.I,
    )
    matches = list(block.finditer(flat))
    if not matches:
        # Some rendered 20-F covers expose the dimension member before the line
        # items and put TradingSymbol before Security12bTitle. Toyota's R1 is:
        # "American Depositary Shares [Member] ... Trading Symbol TM Title of
        # 12(b) Security American Depositary Shares Security Exchange Name NYSE".
        # Reading only the title-first layout misread the later boolean
        # "Trading Symbol Flag" as a ticker.
        symbol_first = re.compile(
            r"Trading Symbol\(?s?\)?\s+(?!Flag\b)([A-Z0-9.\-]{1,12})\s+"
            r"(?:Title of (?:12\(b\) Security|each class)|Security12bTitle)\s*"
            r"(.+?)\s+(?:Security Exchange Name|Name of each exchange)", re.I,
        )
        reversed_matches = list(symbol_first.finditer(flat))
        if reversed_matches:
            out = [
                {"title": match.group(2).strip(" |"),
                 "symbol": match.group(1).strip(" |")}
                for match in reversed_matches
                if 0 < len(match.group(2).strip(" |")) < 400
            ]
            if out:
                return unique_securities(out)
    matches = matches or list(re.finditer(
        r"(?:Title of (?:12\(b\) Security|each class)|Security12bTitle)\s*(.+?)\s*"
        r"Trading Symbol\(?s?\)?\s*(?!Flag\b)([A-Z0-9.\-]{1,12})", flat
    ))
    for match in matches:
        title = match.group(1).strip(" |")
        symbol = " ".join(match.group(2).strip(" |").split())
        if title and len(title) < 400 and 0 < len(symbol) < 40:
            out.append({"title": title, "symbol": symbol})
    if out:
        return unique_securities(out)
    # A filer can tag the symbol and no class title at all — American Vanguard and
    # Manitowoc both do. There is nothing further to learn from their cover, and
    # saying so is worth more than leaving the question open forever.
    bare = re.search(r"Trading Symbol\(?s?\)?\s*([A-Z0-9.\-]{1,12})", flat)
    if bare and "Cover" in flat or (bare and "Document Type" in flat):
        return [{"title": "", "symbol": bare.group(1)}]
    return out


def unique_securities(rows: list[dict]) -> list[dict]:
    """One registered class per exact trading symbol.

    A 20-F can repeat the ADS ticker on the unlisted underlying ordinary-share
    row (LX), while older parsers could also truncate an exchange-rendered debt
    or preferred symbol to the common's plain ticker (HON/PPG/GLP). Storage is
    keyed by ``(cik, symbol)``, so letting the last row win silently changes what
    one priced share means. Prefer the depositary class, then common equity, and
    keep the first row when two descriptions have the same standing.
    """
    winners: dict[str, tuple[int, int, dict]] = {}
    for position, row in enumerate(rows):
        symbol = row.get("symbol") or ""
        title = row.get("title") or ""
        rank = 2 if is_depositary_security(title) else (1 if is_common_equity_security(title) else 0)
        current = winners.get(symbol)
        if current is None or rank > current[0]:
            winners[symbol] = (rank, position, row)
    return [winner[2] for winner in sorted(winners.values(), key=lambda item: item[1])]


def depositary_ratio(title: str) -> Decimal | None:
    """How many underlying shares one receipt stands for, from the title's own
    sentence. None where the title describes no receipt — an ordinary share class
    says nothing about a ratio, which is the right answer for most filers — and
    None where the quantity cannot be read exactly, since a wrong ratio misprices
    every per-share figure."""
    title = title or ""
    if _NOT_A_SHARE_RECEIPT.search(title):
        return None  # a receipt for preferred stock or debt has no common-share ratio
    match = _RATIO.search(title)
    return _quantity(match.group("qty")) if match else None


def is_depositary_security(title: str) -> bool:
    """Whether a registered-class title says the ticker prices a receipt.

    A foreign ordinary/common share needs no conversion. A depositary title does:
    without its underlying-shares-per-receipt ratio, prices and statement figures
    cannot safely be put on one basis.
    """
    return bool(_DEPOSITARY_SECURITY.search(title or ""))


def is_common_equity_security(title: str) -> bool:
    """Whether the registered class is an equity security this screen can price.

    Exact symbol matching can still land on a preferred share, warrant or ETN.
    Those securities do not own the common earnings/book value being screened.
    """
    title = title or ""
    if _NONCOMMON_SECURITY.search(title):
        return False
    return is_depositary_security(title) or bool(_COMMON_EQUITY.search(title))


def is_untraded_underlying(title: str) -> bool:
    """Whether a starred 20-F row names the ordinary shares behind an ADS.

    Foreign covers commonly repeat the ADS symbol on an ordinary-share row and
    mark that row with ``*`` to say the ordinary shares are not themselves
    listed. Such a row cannot establish the priced security's identity.
    """
    title = title or ""
    return (title.rstrip().endswith("*") and not is_depositary_security(title)
            and is_common_equity_security(title))
