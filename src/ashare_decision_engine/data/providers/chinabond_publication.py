"""Cross-check two public renderings of ONE issuer's daily sovereign curve."""

from __future__ import annotations

import re
from datetime import date, datetime, time
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

CN = "https://yield.chinabond.com.cn/cbweb-cbrc-web/cbrc/more"
EN = "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/more?locale=en_US"
CURVE = "ChinaBond Government Bond Yield Curve"
TENORS = {
    CN: ["3月", "6月", "1年", "3年", "5年", "7年", "10年", "30年"],
    EN: ["3M", "6M", "1Y", "3Y", "5Y", "7Y", "10Y", "30Y"],
}
type Table = dict[str, Any]


def release(day: str) -> datetime:
    return datetime.combine(date.fromisoformat(day), time(17, 30), ZoneInfo("Asia/Shanghai"))


def project(tables: list[Table], day: str) -> dict[str, str]:
    """Bind both complete rows to the same exact date, unit, tenor order and issuer."""
    if (
        not isinstance(tables, list)
        or len(tables) != 2
        or day != date.fromisoformat(day).isoformat()
    ):
        raise ValueError("missing ChinaBond table or invalid date")
    for table, (url, labels) in zip(tables, TENORS.items(), strict=True):
        rates = table.get("rates") if isinstance(table, dict) else None
        if (
            not isinstance(rates, list)
            or len(rates) != len(labels)
            or not all(
                isinstance(v, str) and re.fullmatch(r"-?[0-9]{1,2}\.[0-9]{4}", v) for v in rates
            )
            or table
            != dict(endpoint=url, day=day, curve=CURVE, unit="%", tenors=labels, rates=rates)
        ):
            raise ValueError("invalid ChinaBond publication")
    if tables[0]["rates"] != tables[1]["rates"]:
        raise ValueError("ChinaBond publication disagreement")
    return {"cn_1y_pct": tables[0]["rates"][2], "cn_10y_pct": tables[0]["rates"][6]}


class _Rows(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.cell: list[str] | None = None
        self.row: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.rows.append([])
        elif tag == "tr":
            self.row = []
        elif self.row is not None and tag in ("td", "th"):
            self.cell = []

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = self.cell = None
        elif tag == "table":
            self.rows.append([])


def parse(page: str, url: str, day: str) -> Table:
    reader = _Rows()
    reader.feed(page)
    reader.close()
    indexes = [i for i, row in enumerate(reader.rows) if row and row[0] == CURVE]
    if len(indexes) != 1 or not indexes[0]:
        raise ValueError("missing or ambiguous sovereign curve")
    i = indexes[0]
    header = reader.rows[i - 1]
    if not header or header[0].replace(" ", "") != f"{day}(%)" or header[1:] != TENORS[url]:
        raise ValueError("wrong day, unit or tenor order")
    return dict(
        endpoint=url, day=day, curve=CURVE, unit="%", tenors=header[1:], rates=reader.rows[i][1:]
    )


def fetch(url: str, day: str) -> Table:
    import httpx

    if url not in TENORS:
        raise ValueError("unknown curve page")
    raw = bytearray()
    with (
        httpx.Client(timeout=6, follow_redirects=False, trust_env=False) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 524288:
                raise ValueError("curve page beyond budget")
    return parse(raw.decode("utf-8-sig"), url, day)
