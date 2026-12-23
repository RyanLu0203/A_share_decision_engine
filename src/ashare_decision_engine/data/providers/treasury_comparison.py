"""Observation of CNY 2Y/10Y and their spread, by date. No silent substitution for CCDC."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

from ashare_decision_engine.data.providers.enterprise_statements import ENDPOINT as URL
from ashare_decision_engine.data.quote_review import check_eod

ENDPOINT = URL
TABLE = "RPTA_WEB_TREASURYYIELD"
LABEL = "eastmoney_cn_curve"


def validate(row: dict[str, str]) -> None:
    if set(row) != {"two", "ten", "spread"}:
        raise ValueError("incomplete China yield curve")
    two, ten, spread = [Decimal(row[k]) for k in ("two", "ten", "spread")]
    if not all(v.is_finite() and -20 < v < 50 for v in (two, ten, spread)) or abs(
        ten - two - spread
    ) > Decimal("0.00015"):
        raise ValueError("invalid tenor or spread")


def project(body: bytes, days: set[str]) -> dict[str, dict[str, str]]:
    if len(body) > 524288 or not days:
        raise ValueError("unexpected response size or scope")
    raw = json.loads(body, parse_float=Decimal)
    if raw.get("success") is not True:
        raise ValueError("missing curve observations")
    result = {}
    for entry in raw["result"]["data"]:
        day = entry["SOLAR_DATE"][:10]
        if day not in days:
            continue
        observation = [entry[k] for k in ("EMM00588704", "EMM00166466", "EMM01276014")]
        if None in observation:
            continue
        if day in result or entry["SOLAR_DATE"] != day + " 00:00:00":
            raise ValueError("ambiguous curve day")
        row = dict(zip(("two", "ten", "spread"), map(str, observation), strict=True))
        validate(row)
        result[day] = row
    if not result:
        raise ValueError("empty observation")
    return result


def fetch(days: list[str]) -> dict[str, dict[str, str]]:
    import httpx

    check_eod(date.fromisoformat(days[-1]), datetime.now(UTC))
    params = dict(
        reportName=TABLE,
        columns="SOLAR_DATE,EMM00588704,EMM00166466,EMM01276014",
        pageSize="160",
        pageNumber="1",
        sortColumns="SOLAR_DATE",
        sortTypes="-1",
        source="WEB",
        client="WEB",
        filter=f"(SOLAR_DATE>='{days[0]}')(SOLAR_DATE<='{days[-1]}')",
    )
    with httpx.Client(timeout=7, trust_env=False) as client:
        r = client.get(ENDPOINT, params=params)
        r.raise_for_status()
        return project(r.content, set(days))
