"""Four public, independently timed projections for the local simulation only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.providers import diagnosis_context as charts
from ashare_decision_engine.data.providers.diagnosis_history import FIELDS, _rows
from ashare_decision_engine.data.providers.enterprise_statements import ENDPOINT
from ashare_decision_engine.data.quote_review import check_scope

NATIVE = "baostock_paper"
ACTIONS = "eastmoney_distributions"
ENDPOINTS = {
    NATIVE: "baostock.query_history_k_data_plus(flag=3,isST) + query_dividend_data(operate)",
    ACTIONS: ENDPOINT + " [RPT_SHAREBONUS_DET]",
    **{k: charts.ENDPOINTS[k] for k in ("sina_day", "tencent_day")},
}
type Row = dict[str, Any]


def _number(v: Any, divisor: int = 1) -> str:
    d = Decimal(str(v or "0")) / divisor
    if not d.is_finite() or not 0 <= d < 10**14:
        raise ValueError("invalid cash or shares")
    return format(d.normalize(), "f")


def _event(a: Row, day: date, results: Row) -> None:
    if not a["ex"] or a["ex"] > day.isoformat():
        return
    for key in ("record", "ex", "notice", "pay", "listing"):
        if (value := a.get(key)) and date.fromisoformat(value).isoformat() != value:
            raise ValueError("ambiguous corporate event")
    if not a["notice"] <= a["record"] < a["ex"] or a["ex"] in results:
        raise ValueError("disputed ex-date")
    results[a["ex"]] = a


def _native(symbol: str, day: date) -> Row:
    import baostock as bs

    code = symbol[-2:].lower() + "." + symbol[:6]
    start = day - timedelta(days=200)
    events: Row = {}
    quotes: Row = {}
    if bs.login().error_code != "0":
        raise ValueError("no session")
    try:
        reader = bs.query_history_k_data_plus(
            code,
            FIELDS + ",isST",
            start.isoformat(),
            day.isoformat(),
            frequency="d",
            adjustflag="3",
        )
        for d, s, o, h, low, c, p, v, m, f, t, r in _rows(reader, 201):
            if (
                s != code
                or f != "3"
                or d in quotes
                or not start <= date.fromisoformat(d) <= day
                or t not in ("0", "1")
                or r not in ("0", "1")
            ):
                raise ValueError("unexpected raw session")
            quotes[d] = dict(
                ohlc=[_number(k) for k in (o, h, low, c)],
                pre=_number(p),
                shares=int(v or 0),
                amount=_number(m),
                halt=t == "0",
                risk=r != "0",
            )
        for year in range(start.year, day.year + 1):
            reader = bs.query_dividend_data(code=code, year=str(year), yearType="operate")
            for values in _rows(reader, 20):
                a = dict(zip(reader.fields, values, strict=True))
                if a["code"] != code:
                    raise ValueError("mismatched distribution issuer")
                if a["dividOperateDate"] < start.isoformat():
                    continue
                _event(
                    dict(
                        ex=a["dividOperateDate"],
                        notice=a["dividPlanDate"],
                        record=a["dividRegistDate"],
                        pay=a["dividPayDate"],
                        listing=a["dividStockMarketDate"],
                        cash=_number(a["dividCashPsBeforeTax"]),
                        bonus=_number(
                            Decimal(a["dividStocksPs"] or "0")
                            + Decimal(a["dividReserveToStockPs"] or "0")
                        ),
                    ),
                    day,
                    events,
                )
    finally:
        bs.logout()
    if not quotes:
        raise ValueError("missing opening quotes")
    return dict(quotes=quotes, actions=events)


def _em(symbol: str, day: date) -> Row:
    import httpx

    params = dict(
        reportName="RPT_SHAREBONUS_DET",
        columns="ALL",
        filter=f'(SECURITY_CODE="{symbol[:6]}")',
        pageSize="30",
        pageNumber="1",
        sortColumns="EX_DIVIDEND_DATE",
        sortTypes="-1",
        source="WEB",
        client="WEB",
    )
    with httpx.Client(timeout=6, trust_env=False) as client:
        response = client.get(ENDPOINT, params=params)
        response.raise_for_status()
    if len(response.content) > 262144:
        raise ValueError("unexpected response size")
    data = json.loads(response.content, parse_float=Decimal)
    if data.get("success") is not True:
        raise ValueError("missing entitlement records")
    events: Row = {}
    for a in data["result"]["data"]:
        if a["SECUCODE"] != symbol:
            raise ValueError("wrong issuer")
        ex = (a["EX_DIVIDEND_DATE"] or "")[:10]
        if a["ASSIGN_PROGRESS"] != "实施分配" or ex < (day - timedelta(days=200)).isoformat():
            continue
        bonus = (a["BONUS_RATIO"] or 0) + (a["IT_RATIO"] or 0)
        if a["BONUS_IT_RATIO"] is not None and a["BONUS_IT_RATIO"] != bonus:
            raise ValueError("conflicting bonus ratio")
        _event(
            dict(
                ex=ex,
                record=a["EQUITY_RECORD_DATE"][:10],
                notice=a["NOTICE_DATE"][:10],
                cash=_number(a["PRETAX_BONUS_RMB"], 10),
                bonus=_number(bonus, 10),
            ),
            day,
            events,
        )
    return dict(actions=events)


def fetch(provider: str, symbol: str, day: date) -> dict[str, str]:
    check_scope(symbol, day, datetime.now(UTC))
    if provider in ("sina_day", "tencent_day"):
        return charts.fetch(provider, symbol, day)
    if provider not in ENDPOINTS:
        raise ValueError("unknown source")
    return {
        "data": json.dumps(
            _native(symbol, day) if provider == NATIVE else _em(symbol, day), allow_nan=False
        )
    }
