"""SZSE exchange-wide financing spot checks on each year's first sample session."""

from __future__ import annotations

import json
import re
from datetime import date
from urllib.parse import urlencode

from flow_sse import fetch_exchange

from ashare_decision_engine.data.providers.public_activity import ENDPOINTS, _unique

_SAMPLE = {
    day.year: day
    for day in (
        date(2014, 4, 2),
        date(2015, 1, 5),
        date(2016, 1, 4),
        date(2017, 1, 3),
        date(2018, 1, 2),
        date(2019, 1, 2),
        date(2020, 1, 2),
        date(2021, 1, 4),
        date(2022, 1, 4),
        date(2023, 1, 3),
        date(2024, 1, 2),
    )
}


def _sample_day(year: int) -> date:
    if type(year) is not int or year not in _SAMPLE:
        raise ValueError("SZSE year outside the V4 development sample")
    return _SAMPLE[year]


def url_for(year: int) -> str:
    query = urlencode(
        {
            "SHOWTYPE": "JSON",
            "CATALOGID": "1837_xxpl",
            "TABKEY": "tab1",
            "txtDate": _sample_day(year).isoformat(),
            "tab1PAGENO": "1",
        }
    )
    return f"{ENDPOINTS['szse_margin']}?{query}"


def fetch_year(year: int) -> bytes:
    return fetch_exchange("szse_margin", url_for(year))


def _cny(value: object) -> int:
    # One printed unit of 0.01 亿元 represents one million yuan.
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[0-9]{1,9}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,2})\.[0-9]{2}", value
    ):
        raise ValueError("invalid SZSE amount")
    return int(value.replace(",", "").replace(".", "")) * 1_000_000


def parse_year(year: int, raw: bytes) -> dict[date, tuple[int, int]]:
    """Return one rounded balance and buy amount in CNY, solely for cross-checks."""
    day = _sample_day(year)
    if not raw or len(raw) > 64 * 1024:
        raise ValueError("invalid SZSE sample size")
    try:
        tables = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("invalid SZSE financing JSON") from exc
    if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict):
        raise ValueError("expected a single SZSE table")
    table = tables[0]
    meta, rows = table.get("metadata"), table.get("data")
    if (
        table.get("error")
        or not isinstance(meta, dict)
        or meta.get("catalogid") != "1837_xxpl"
        or meta.get("tabkey") != "tab1"
        or meta.get("name") != "融资融券交易总量"
        or meta.get("subname") != day.isoformat()
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], dict)
    ):
        raise ValueError("unexpected SZSE market or date")
    cols, conditions = meta.get("cols"), meta.get("conditions")
    if (
        not isinstance(cols, dict)
        or cols.get("jrrzye") != "融资余额<br>(亿元)"
        or cols.get("jrrzmr") != "融资买入额<br>(亿元)"
        or not isinstance(conditions, list)
        or len(conditions) != 2
        or not all(isinstance(c, dict) for c in conditions)
        or sorted((str(c.get("name")), str(c.get("defaultValue"))) for c in conditions)
        != [("txtDate", day.isoformat()), ("txtZqdm", "")]
    ):
        raise ValueError("invalid SZSE units or filters")
    return {day: (_cny(rows[0].get("jrrzye")), _cny(rows[0].get("jrrzmr")))}
