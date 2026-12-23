"""Exact-date sovereign yields for research, in percentage points (2.5 means 2.5%).

The day is local to the publishing market. These feeds expose historical observations
without proof of first publication or vintage. In particular, a US observation cannot
be treated as information available at the same date's Shanghai close.
"""

from __future__ import annotations

import json
import re
from datetime import date
from xml.etree import ElementTree as ET

ENDPOINTS: dict[str, str] = {
    "chinabond": "https://yield.chinabond.com.cn/cbweb-mn/pgxh/historyQuery",
    "us_treasury": "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml",
}
DOCUMENTATION: dict[str, str] = {
    "chinabond": "https://yield.chinabond.com.cn/cbweb-mn/pgxh/showHistory",
    "us_treasury": "https://home.treasury.gov/treasury-daily-interest-rate-xml-feed",
}
_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
    "d": "http://schemas.microsoft.com/ado/2007/08/dataservices",
}


def _download(provider: str, params: dict[str, str]) -> str:
    import httpx

    with (
        httpx.Client(timeout=6, follow_redirects=False, trust_env=False) as client,
        client.stream("GET", ENDPOINTS[provider], params=params) as response,
    ):
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 524288:
                raise ValueError("rate response beyond budget")
    return raw.decode("utf-8-sig")


def _percent(value: object) -> str:
    # Both feeds quote percent directly. Zero and negative yields are meaningful.
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,12})?", value):
        raise ValueError("missing or invalid yield in percent")
    return value


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate curve field")
    return fields


def _chinabond(day: str) -> dict[str, str]:
    data = _download(
        "chinabond", {"startDate": day, "endDate": day, "gjqx": "0", "locale": "cn_ZH"}
    )
    rows = json.loads(data, object_pairs_hook=_unique_fields)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError("expected exactly one ChinaBond observation")
    row = rows[0]
    if row.get("workTime") != day or row.get("qxmc") != "中债国债收益率曲线":
        raise ValueError("unexpected ChinaBond curve or day")
    return {"cn_1y_pct": _percent(row.get("oneYear")), "cn_10y_pct": _percent(row.get("tenYear"))}


def _field(row: ET.Element, name: str) -> str:
    elements = row.findall("d:" + name, _NS)
    if len(elements) != 1 or elements[0].get("{" + _NS["m"] + "}null") == "true":
        raise ValueError("missing or ambiguous US Treasury field")
    return elements[0].text or ""


def _us_treasury(day: date) -> dict[str, str]:
    data = _download(
        "us_treasury",
        {"data": "daily_treasury_yield_curve", "field_tdr_date_value_month": day.strftime("%Y%m")},
    )
    if "<!DOCTYPE" in data:
        raise ValueError("unexpected document type in Treasury feed")
    try:
        feed = ET.fromstring(data)
    except ET.ParseError:
        raise ValueError("invalid Treasury XML") from None
    if feed.findtext("a:title", namespaces=_NS) != "DailyTreasuryYieldCurveRateData":
        raise ValueError("unexpected Treasury curve")
    observations = [
        row
        for row in feed.findall("a:entry/a:content/m:properties", _NS)
        if _field(row, "NEW_DATE") == day.isoformat() + "T00:00:00"
    ]
    if len(observations) != 1:
        raise ValueError("expected exactly one US Treasury observation for this day")
    row = observations[0]
    return {
        "us_2y_pct": _percent(_field(row, "BC_2YEAR")),
        "us_10y_pct": _percent(_field(row, "BC_10YEAR")),
    }


def fetch_rates(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    """Return one market's sovereign yields. The stock symbol never leaves the caller."""
    if type(trade_date) is not date:
        raise ValueError("expected a market observation date")
    if provider == "chinabond":
        return _chinabond(trade_date.isoformat())
    if provider == "us_treasury":
        return _us_treasury(trade_date)
    raise ValueError("unknown public rates provider")


def chinabond_window(start: date, end: date) -> dict[str, dict[str, str]]:
    """One bounded cross-check of dated missing closes. No interpolation or change of issuer."""
    if not 0 <= (end - start).days <= 150:
        raise ValueError("unsupported curve period")
    raw = _download(
        "chinabond",
        {
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "gjqx": "0",
            "locale": "cn_ZH",
        },
    )
    rows = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(rows, list) or len(rows) > (end - start).days + 1:
        raise ValueError("invalid curve list")
    found: dict[str, dict[str, str]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("qxmc") != "中债国债收益率曲线":
            raise ValueError("wrong yield series")
        stamp = row["workTime"]
        dt = date.fromisoformat(stamp)
        if stamp != dt.isoformat() or not start <= dt <= end or stamp in found:
            raise ValueError("duplicate or unrelated trading date")
        found[stamp] = {
            "cn_1y_pct": _percent(row.get("oneYear")),
            "cn_10y_pct": _percent(row.get("tenYear")),
        }
    return found
