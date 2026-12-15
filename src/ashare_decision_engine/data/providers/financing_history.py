"""Eastmoney main-board margin cross-sections, distinct from order-size net flows."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

from ashare_decision_engine.data.providers import annual_statements as feed
from ashare_decision_engine.data.quote_review import check_eod

PROVIDER = "eastmoney_financing"
ENDPOINT = feed.ENDPOINTS["eastmoney_fy_profit"]
REPORT = "RPTA_WEB_RZRQ_GGMX"
COLUMNS = (
    "DATE",
    "TRADE_MARKET",
    "SCODE",
    "SECUCODE",
    "RZYE",
    "RZMRE",
    "RZCHE",
    "RZJME",
    "RZJME5D",
)
_FIELDS = ("balance", "buy", "repaid", "net", "net5")
_MARKET = {"SH": "上交所主板", "SZ": "深交所主板"}
_SIZE = 500


def parse(day: date, values: dict[str, str]) -> dict[str, dict[str, int | None]]:
    if type(values) is not dict or not 0 < len(values) <= 6000:
        raise ValueError("invalid financing coverage")
    records = {}
    for symbol, v in values.items():
        if not feed._main(symbol) or type(v) is not str or len(v) > 256:
            raise ValueError("invalid financing key")
        r = json.loads(v, object_pairs_hook=feed._unique)
        if (
            type(r) is not dict
            or r.keys() != set(_FIELDS) | {"day"}
            or r["day"] != day.isoformat()
            or feed._dump(r) != v
            or any(
                r[k] is not None and (type(r[k]) is not int or abs(r[k]) >= 10**18) for k in _FIELDS
            )
            or any(r[k] is not None and r[k] < 0 for k in ("balance", "buy", "repaid"))
            or (
                all(r[k] is not None for k in ("buy", "repaid", "net"))
                and r["buy"] - r["repaid"] != r["net"]
            )
        ):
            raise ValueError("inconsistent margin financing amounts")
        records[symbol] = {k: r[k] for k in _FIELDS}
    return records


def fetch(job: str, symbol: str, trade_date: date) -> dict[str, str]:
    import httpx

    day = date.fromisoformat(job)
    if day >= trade_date:
        raise ValueError("strictly lagged financing dates required")
    check_eod(trade_date, datetime.now(UTC))
    total = None
    previous = ""
    values = {}
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        for page in range(1, 13):
            params = {
                "reportName": REPORT,
                "columns": ",".join(COLUMNS),
                "filter": f"""(DATE='{day}')(TRADE_MARKET in ("上交所主板","深交所主板"))""",
                "pageNumber": str(page),
                "pageSize": str(_SIZE),
                "sortColumns": "SECUCODE",
                "sortTypes": "1",
                "source": "WEB",
                "client": "WEB",
            }
            n, rows = feed._page_rows(client, ENDPOINT, params, page, _SIZE)
            if n > 6000 or (total is not None and n != total):
                raise ValueError("financing pagination changed")
            total = n
            for row in rows:
                if type(row) is not dict or row.keys() != set(COLUMNS):
                    raise ValueError("invalid financing fields")
                code = row["SECUCODE"]
                if (
                    not feed._main(code)
                    or code <= previous
                    or row["SCODE"] != code[:6]
                    or row["TRADE_MARKET"] != _MARKET[code[-2:]]
                    or feed._day(row["DATE"]) != job
                ):
                    raise ValueError("wrong financing date, venue or identity")
                previous = code
                amounts = dict(zip(_FIELDS, (row[k] for k in COLUMNS[4:]), strict=True))
                values[code] = feed._dump({"day": job, **amounts})
            if page * _SIZE >= n:
                break
    parse(day, values)
    return values
