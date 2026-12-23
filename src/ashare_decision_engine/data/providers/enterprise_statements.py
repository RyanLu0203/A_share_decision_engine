"""A versioned, minimal CNY projection of four *related* F10 annual tables."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.providers import annual_statements as annual
from ashare_decision_engine.data.quote_review import check_eod

ENDPOINT = annual.ENDPOINTS["eastmoney_fy_equity"]
TABLES = dict(
    balance="RPT_F10_FINANCE_GBALANCE",
    income="RPT_F10_FINANCE_GINCOME",
    cash="RPT_F10_FINANCE_GCASHFLOW",
    check="RPT_F10_FINANCE_MAINFINADATA",
)
FIELDS = {
    "balance": dict(
        assets="TOTAL_ASSETS",
        short="SHORT_LOAN",
        long="LONG_LOAN",
        lease="LEASE_LIAB",
        bonds="BOND_PAYABLE",
        shortBonds="SHORT_BOND_PAYABLE",
        due="NONCURRENT_LIAB_1YEAR",
        minority="MINORITY_EQUITY",
        equity="TOTAL_EQUITY",
        parent="TOTAL_PARENT_EQUITY",
        instruments="OTHER_EQUITY_TOOL",
        preferred="PREFERRED_SHARES",
        perpetual="PERPETUAL_BOND",
        money="MONETARYFUNDS",
        shares="SHARE_CAPITAL",
    ),
    "income": dict(
        revenue="OPERATE_INCOME",
        profit="NETPROFIT",
        pretax="TOTAL_PROFIT",
        interestCost="FE_INTEREST_EXPENSE",
        interestIncome="FE_INTEREST_INCOME",
        attributable="PARENT_NETPROFIT",
        recurring="DEDUCT_PARENT_NETPROFIT",
    ),
    "cash": dict(
        cash="END_CCE",
        cfo="NETCASH_OPERATE",
        capex="CONSTRUCT_LONG_ASSET",
        fixed="FA_IR_DEPR",
        altFixed="OILGAS_BIOLOGY_DEPR",
        intangible="IA_AMORTIZE",
        deferred="LPE_AMORTIZE",
        rightUse="USERIGHT_ASSET_AMORTIZE",
        cashProfit="NETPROFIT",
    ),
    "check": dict(perEbit="PER_EBIT", debtPct="INTEREST_DEBT_RATIO", roicPct="ROIC"),
}
SIZE = 500
type Row = dict[str, Any]


def decode(job: str, day: date, items: dict[str, str]) -> Row:
    if job not in TABLES or (day.month, day.day) != (12, 31) or not 0 < len(items) <= 10000:
        raise ValueError("incorrect annual scope")
    out: Row = {}
    for symbol, raw in items.items():
        item = json.loads(raw, object_pairs_hook=annual._unique)
        if (
            not annual._main(symbol)
            or item.keys() != set(FIELDS[job]) | {"org", "published", "updated", "type"}
            or not re.fullmatch(r"[0-9A-Za-z]{1,40}", item["org"])
            or item["type"] not in ("通用", "保险", "证券", "银行")
            or annual._dump(item) != raw
        ):
            raise ValueError("bad issuer or financial observation")
        for k in ("published", "updated"):
            if item[k] is not None:
                d = date.fromisoformat(item[k])
                if d <= day or d.isoformat() != item[k]:
                    raise ValueError("incorrect fiscal period")
        for k in FIELDS[job]:
            value = item[k]
            if value is not None and (
                not isinstance(value, str)
                or not annual._AMOUNT.fullmatch(value)
                or annual._amount(Decimal(value)) != value
            ):
                raise ValueError("invalid CNY amount")
        out[symbol] = item
    return out


def fetch(job: str, symbol: str, day: date) -> dict[str, str]:
    import httpx

    if (day.month, day.day) != (12, 31) or job not in TABLES:
        raise ValueError("annual statement expected")
    check_eod(day, datetime.now(UTC))
    keys = annual._COMMON + annual._DETAIL + tuple(FIELDS[job].values())
    records = {}
    size = 50 if job == "check" else SIZE
    previous = ""
    expected = None
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        for page in range(1, 12000 // size + 1):
            n, rows = annual._page(
                client, "eastmoney_fy_equity", keys, day, page, report=TABLES[job], page_size=size
            )
            if expected is not None and n != expected:
                raise ValueError("inconsistent report count")
            expected = n
            for row in rows:
                if row.keys() != set(keys):
                    raise ValueError("unexpected annual columns")
                code = row["SECUCODE"]
                if (
                    code <= previous
                    or row["SECURITY_CODE"] != code[:6]
                    or row["SECURITY_TYPE_CODE"] not in ("058001001", "058001008")
                    or row["REPORT_DATE"] != f"{day.isoformat()} 00:00:00"
                ):
                    raise ValueError("wrong or duplicate financial observation")
                previous = code
                if re.fullmatch(r"A[0-9]{5}\.(SH|SZ|BJ)", code) or not annual._main(code):
                    continue
                if row["CURRENCY"] != "CNY" or row["REPORT_TYPE"] != "年报":
                    raise ValueError("unexpected currency or fiscal period")
                records[code] = annual._dump(
                    dict(
                        org=row["ORG_CODE"],
                        type=row["ORG_TYPE"],
                        published=annual._day(row["NOTICE_DATE"]),
                        updated=annual._day(row["UPDATE_DATE"]),
                        **{k: annual._amount(row[field]) for k, field in FIELDS[job].items()},
                    )
                )
            if page * size >= n:
                break
        else:
            raise ValueError("incomplete annual table")
    decode(job, day, records)
    return records
