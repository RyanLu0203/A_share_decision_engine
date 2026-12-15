"""Cumulative statutory-period statements. F10 and DMSK share a vendor."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime

from ashare_decision_engine.data.providers import annual_statements as feed
from ashare_decision_engine.data.quote_review import check_eod

ENDPOINT = feed.ENDPOINTS["eastmoney_fy_profit"]
TABLES = {
    "income": feed.REPORTS["eastmoney_fy_profit"],
    "check_profit": feed.REPORTS["eastmoney_check_profit"],
    "cash": feed.REPORTS["eastmoney_fy_cfo"],
    "check_cash": feed.REPORTS["eastmoney_check_cfo"],
    "balance": feed.REPORTS["eastmoney_fy_equity"],
}
_FIELDS = {
    "income": {"profit": "PARENT_NETPROFIT", "revenue": "OPERATE_INCOME"},
    "cash": {"cfo": "NETCASH_OPERATE"},
    "balance": {
        "assets": "TOTAL_ASSETS",
        "liabilities": "TOTAL_LIABILITIES",
        "equity": "TOTAL_PARENT_EQUITY",
        "total_equity": "TOTAL_EQUITY",
    },
    "check_profit": {"profit": "PARENT_NETPROFIT"},
    "check_cash": {"cfo": "NETCASH_OPERATE"},
}
_PERIODS = {
    (3, 31): ("一季报", "003"),
    (6, 30): ("中报", "002"),
    (9, 30): ("三季报", "004"),
    (12, 31): ("年报", "001"),
}
_METADATA = {"issuer", "type", "period", "notice", "update"}
type Statement = dict[str, str | None]


def _scope(kind: str, period: date) -> tuple[str, str]:
    if kind not in TABLES or type(period) is not date or (period.month, period.day) not in _PERIODS:
        raise ValueError("expected a supported fiscal quarter end")
    return _PERIODS[period.month, period.day]


def parse(kind: str, period: date, values: dict[str, str]) -> dict[str, Statement]:
    """Reject unversioned fields and inconsistent identities even on local replay."""
    _scope(kind, period)
    if type(values) is not dict or not 0 < len(values) <= feed._MAX_PAGES * feed._PAGE_SIZE:
        raise ValueError("invalid statement projection")
    result: dict[str, Statement] = {}
    for code, raw in values.items():
        if not feed._main(code) or type(raw) is not str or len(raw) > 512:
            raise ValueError("invalid security or record")
        row = json.loads(raw, object_pairs_hook=feed._unique)
        if (
            type(row) is not dict
            or row.keys() != _METADATA | _FIELDS[kind].keys()
            or any(x is not None and type(x) is not str for x in row.values())
            or not re.fullmatch(r"[0-9]{1,24}", row["issuer"] or "")
            or row["period"] != period.isoformat()
            or row["type"] not in (None, "通用", "银行", "证券", "保险")
            or (kind.startswith("check_") and (row["type"] or row["update"]))
            or any(row[k] is not None and not feed._AMOUNT.fullmatch(row[k]) for k in _FIELDS[kind])
            or feed._dump(row) != raw
        ):
            raise ValueError("invalid quarterly observation")
        for field in ("notice", "update"):
            stamp = row[field]
            if stamp is not None and (
                date.fromisoformat(stamp).isoformat() != stamp or stamp <= period.isoformat()
            ):
                raise ValueError("invalid quarterly publication date")
        result[code] = row
    return result


def fetch(kind: str, period: date) -> dict[str, str]:
    """Do not relax the annual-only scope of the monthly valuation pipeline."""
    import httpx

    label, period_code = _scope(kind, period)
    check_eod(period, datetime.now(UTC))
    check = kind.startswith("check_")
    columns = _FIELDS[kind]
    fields = feed._COMMON + (feed._SUMMARY if check else feed._DETAIL) + tuple(columns.values())
    previous = ""
    total = None
    result = {}
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        for page in range(1, feed._MAX_PAGES + 1):
            n, rows = feed._page(
                client, "eastmoney_fy_profit", fields, period, page, report=TABLES[kind]
            )
            if total is not None and total != n:
                raise ValueError("statement pagination changed")
            total = n
            for row in rows:
                if type(row) is not dict or row.keys() != set(fields):
                    raise ValueError("unexpected statement fields")
                code = row["SECUCODE"]
                if (
                    not isinstance(code, str)
                    or code <= previous
                    or row["SECURITY_CODE"] != code[:6]
                    or row["SECURITY_TYPE_CODE"] not in ("058001001", "058001008")
                    or feed._day(row["REPORT_DATE"]) != period.isoformat()
                ):
                    raise ValueError("duplicate, unsorted or wrong-period statement")
                previous = code
                if re.fullmatch(r"A[0-9]{5}\.(SH|SZ|BJ)", code) or not feed._main(code):
                    continue
                if check:
                    if row["DATE_TYPE_CODE"] != period_code or row["REPORT_TYPE_CODE"] != "001":
                        raise ValueError("unexpected quarterly comparison scope")
                elif row["CURRENCY"] != "CNY" or row["REPORT_TYPE"] != label:
                    raise ValueError("expected cumulative CNY filing")
                result[code] = feed._dump(
                    {
                        "issuer": row["ORG_CODE"],
                        "type": row.get("ORG_TYPE"),
                        "period": period.isoformat(),
                        "notice": feed._day(row["NOTICE_DATE"]),
                        "update": feed._day(row.get("UPDATE_DATE")),
                        **{k: feed._amount(row[col]) for k, col in columns.items()},
                    }
                )
            if page * feed._PAGE_SIZE >= n:
                break
    parse(kind, period, result)
    return result
