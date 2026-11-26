"""A dashboard payload's rows, decoded one at a time.

`json.loads` of the 433 MB payload holds about 4 GB of objects. Keeping the text
and decoding each row when it is needed holds the text alone, which leaves room
for worker processes inside the machine's memory budget.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_DECODER = json.JSONDecoder()
_WHITESPACE = re.compile(r"\s*")


class PayloadRows:
    """Rows in file order; each row's ticker and CIK are known without keeping it."""

    def __init__(self, path: str | Path):
        self.text = Path(path).read_text(encoding="utf-8")
        found = re.search(r'"rows"\s*:\s*\[', self.text)
        if found is None:
            raise ValueError(f"{path} has no rows array")
        self.spans: list[tuple[int, int]] = []
        self.tickers: list[str | None] = []
        self.ciks: list[str | None] = []
        at = _WHITESPACE.match(self.text, found.end()).end()
        while self.text[at] != "]":
            row, end = _DECODER.raw_decode(self.text, at)
            self.spans.append((at, end))
            self.tickers.append(row.get("ticker"))
            self.ciks.append(row.get("cik"))
            at = _WHITESPACE.match(self.text, end).end()
            if self.text[at] == ",":
                at = _WHITESPACE.match(self.text, at + 1).end()

    def __len__(self) -> int:
        return len(self.spans)

    def text_of(self, index: int) -> str:
        start, end = self.spans[index]
        return self.text[start:end]

    def row(self, index: int) -> dict:
        return json.loads(self.text_of(index))
