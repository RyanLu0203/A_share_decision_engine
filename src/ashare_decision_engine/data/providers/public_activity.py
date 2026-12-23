"""Exact-date public margin observations and a separately labelled order-size proxy."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Context, Decimal, InvalidOperation, localcontext
from time import monotonic
from typing import Any

from ashare_decision_engine.data.providers.common import NoObservationError
from ashare_decision_engine.data.quote_review import check_scope

ENDPOINTS = {
    "sse_margin": "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do",
    "szse_margin": "https://www.szse.cn/api/report/ShowReport/data",
    "eastmoney_flow": "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
}
DOCUMENTATION = {
    "sse_margin": "https://www.sse.com.cn/market/othersdata/margin/detail/",
    "szse_margin": "https://www.szse.cn/disclosure/margin/margin/index.html",
    "eastmoney_flow": "https://data.eastmoney.com/zjlx/detail.html",
}
MARGIN_FIELDS = ("financing_buy_cny", "financing_balance_cny", "short_sale_shares")
FLOW_FIELDS = ("main_net_cny", "small_net_cny", "medium_net_cny", "large_net_cny", "xl_net_cny")


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate field")
    return result


def _get(provider: str, params: dict[str, str], *, referer: str | None = None) -> Any:
    import httpx

    deadline = monotonic() + 6
    try:
        with (
            httpx.Client(timeout=6, trust_env=False, follow_redirects=False) as client,
            client.stream(
                "GET",
                ENDPOINTS[provider],
                params=params,
                headers={"Referer": referer or DOCUMENTATION[provider]},
            ) as response,
        ):
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_bytes(chunk_size=16384):
                if monotonic() > deadline or len(raw) + len(chunk) > 524288:
                    raise ValueError("activity payload exceeds limit")
                raw.extend(chunk)
        if "cb" in params:
            # The public stock history page wraps JSON in one named callback.
            # Treat the payload as data only. Never execute script, strip arbitrary
            # arguments or accept additional statements.
            callback = params["cb"]
            if provider != "eastmoney_flow" or callback != "ashareTable":
                raise ValueError("unknown response wrapper")
            prefix = (callback + "(").encode("ascii")
            raw = raw.strip()
            if not raw.startswith(prefix) or not raw.endswith(b");"):
                raise ValueError("invalid response wrapper")
            raw = raw[len(prefix) : -2]
        return json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)
    except (httpx.HTTPError, json.JSONDecodeError, UnicodeError, RecursionError, InvalidOperation):
        raise ValueError("public activity source unavailable or invalid") from None


def _number(value: object, scale: int = 1, *, signed: bool = False, shares: bool = False) -> str:
    text = str(value)
    if not re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,6})?", text):
        raise ValueError("invalid activity field")
    with localcontext(Context(prec=48)):
        result = Decimal(text) * scale
    if result < 0 and not signed:
        raise ValueError("negative margin observation")
    if shares and result != result.to_integral_value():
        raise ValueError("fractional short-sale shares")
    return format(result, "f")


def _single(value: object) -> dict[str, Any]:
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ValueError("expected exactly one activity observation")
    return value[0]


def _one(value: object) -> bool:
    return type(value) is int and value == 1


def _empty_page(count: object, pages: object, page: object) -> bool:
    return type(count) is int and count == 0 and type(pages) is int and pages == 0 and _one(page)


def _szse(code: str, day: str) -> dict[str, str]:
    response = _get(
        "szse_margin",
        {
            "SHOWTYPE": "JSON",
            "CATALOGID": "1837_xxpl",
            "TABKEY": "tab2",
            "txtDate": day,
            "txtZqdm": code,
            "tab2PAGENO": "1",
        },
    )
    table = _single(response)
    meta = table["metadata"]
    conditions = {item["name"]: item["defaultValue"] for item in meta["conditions"]}
    columns = meta["cols"]
    if (
        table.get("error") is None
        and meta["catalogid"] == "1837_xxpl"
        and meta["tabkey"] == "tab2"
        and meta["subname"] in ("", day)
        and len(meta["conditions"]) == 2
        and conditions == {"txtDate": day, "txtZqdm": code}
        and table["data"] == []
        and _empty_page(meta["recordcount"], meta["pagecount"], meta["pageno"])
    ):
        raise NoObservationError("no matching SZSE margin row")
    row = _single(table["data"])
    if (
        table.get("error")
        or meta["catalogid"] != "1837_xxpl"
        or meta["tabkey"] != "tab2"
        or meta["subname"] != day
        or len(meta["conditions"]) != len(conditions)
        or conditions != {"txtDate": day, "txtZqdm": code}
        or not all(_one(meta[field]) for field in ("recordcount", "pageno", "pagecount"))
        or row["zqdm"] != code
        or columns["jrrzmr"] != "融资买入额<br>(亿元)"
        or columns["jrrzye"] != "融资余额<br>(亿元)"
        or columns["jrrjmc"] != "融券卖出量<br>(万股/万份)"
    ):
        raise ValueError("SZSE margin scope or unit mismatch")
    # The public table rounds in hundreds of millions of CNY / ten thousand shares.
    return {
        "financing_buy_cny": _number(row["jrrzmr"], 100_000_000),
        "financing_balance_cny": _number(row["jrrzye"], 100_000_000),
        "short_sale_shares": _number(row["jrrjmc"], 10_000, shares=True),
    }


def _sse(code: str, day: str) -> dict[str, str]:
    compact = day.replace("-", "")
    response = _get(
        "sse_margin",
        {
            "isPagination": "true",
            "tabType": "mxtype",
            "detailsDate": compact,
            "stockCode": code,
            "pageHelp.pageSize": "5",
            "pageHelp.pageNo": "1",
        },
    )
    page = response["pageHelp"]
    if (
        response["result"] == page["data"] == []
        and response.get("actionErrors") == []
        and response.get("fieldErrors") == {}
        and response["tabType"] == "mxtype"
        and response["detailsDate"] == compact
        and response["stockCode"] == code
        and _empty_page(page["total"], page["pageCount"], page["pageNo"])
    ):
        raise NoObservationError("no matching SSE margin row")
    row = _single(response["result"])
    if (
        response.get("actionErrors")
        or response.get("fieldErrors")
        or response["tabType"] != "mxtype"
        or not all(_one(page[field]) for field in ("total", "pageNo", "pageCount"))
        or page["data"] != [row]
        or response["detailsDate"] != compact
        or response["stockCode"] != code
        or row["opDate"] != compact
        or row["stockCode"] != code
    ):
        raise ValueError("SSE margin scope mismatch")
    return {
        "financing_buy_cny": _number(row["rzmre"]),
        "financing_balance_cny": _number(row["rzye"]),
        "short_sale_shares": _number(row["rqmcl"], shares=True),
        "financing_repaid_cny": _number(row["rzche"]),
    }


def _flow_rows(symbol: str) -> dict[str, list[str]]:
    market = 1 if symbol.endswith(".SH") else 0
    code = symbol[:6]
    data = _get(
        "eastmoney_flow",
        {
            "secid": f"{market}.{code}",
            "klt": "101",
            "lmt": "120",
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56",
        },
    )
    payload = data["data"]
    if (
        type(data["rc"]) is not int
        or data["rc"] != 0
        or payload["code"] != code
        or type(payload["market"]) is not int
        or payload["market"] != market
    ):
        raise ValueError("flow scope mismatch")
    rows = payload["klines"]
    if not isinstance(rows, list) or not 0 < len(rows) <= 120:
        raise ValueError("invalid flow window")
    by_date: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, str):
            raise ValueError("invalid flow row")
        observed, *values = row.split(",")
        if (
            len(values) != len(FLOW_FIELDS)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", observed)
            or observed in by_date
        ):
            raise ValueError("invalid or repeated flow date or fields")
        date.fromisoformat(observed)
        by_date[observed] = values
    return by_date


def flow_window(symbol: str, days: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """Use one provider request for the review day and the specified earlier sessions."""
    if not 1 <= len(days) <= 120 or tuple(sorted(set(days))) != days:
        raise ValueError("invalid requested flow window")
    check_scope(symbol, date.fromisoformat(days[-1]), datetime.now(UTC))
    by_date = _flow_rows(symbol)
    if days[-1] not in by_date:
        raise ValueError("requested date outside the available flow window")
    return {
        day: {
            key: _number(v, signed=True) for key, v in zip(FLOW_FIELDS, by_date[day], strict=True)
        }
        for day in days
        if day in by_date
    }


def _flow(symbol: str, day: str) -> dict[str, str]:
    return flow_window(symbol, (day,))[day]


def fetch_activity(provider: str, symbol: str, trade_date: date) -> dict[str, str]:
    if type(trade_date) is not date or not isinstance(symbol, str):
        raise ValueError("expected a security symbol and a trading date")
    check_scope(symbol, trade_date, datetime.now(UTC))
    try:
        if provider == "szse_margin" and symbol.endswith(".SZ"):
            return _szse(symbol[:6], trade_date.isoformat())
        if provider == "sse_margin" and symbol.endswith(".SH"):
            return _sse(symbol[:6], trade_date.isoformat())
        if provider == "eastmoney_flow":
            return _flow(symbol, trade_date.isoformat())
    except (KeyError, TypeError, AttributeError):
        raise ValueError("unexpected public activity response") from None
    raise ValueError("unsupported venue")
