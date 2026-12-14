"""Explicitly fictional UI fixture, scored by the regular deterministic models."""

from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import Decimal

from ashare_decision_engine.features.financial_quality import POLICY, score_quality
from ashare_decision_engine.features.quality_inputs import COLUMNS, Parsed
from ashare_decision_engine.features.valuation import POLICY as VALUE_POLICY
from ashare_decision_engine.features.valuation import Observation, score_month
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.reporting.diagnosis_snapshot import stock

_SECTORS = [
    "示例机械",
    "示例医药",
    "示例电气",
    "示例食品",
    "示例服务",
    "示例软件",
    "示例化工",
    "示例运输",
]
_DAY = date(2025, 6, 30)
_CLOCK = "2025-07-01T07:00:00Z"


def sample() -> Row:
    observations = []
    prices = {}
    parsed: dict[str, Parsed] = {}
    names = {}
    days = [_DAY - timedelta(days=i) for i in range(29, -1, -1)]
    sessions = [d.isoformat() for d in days if d.weekday() < 5]
    for group, sector in enumerate(_SECTORS):
        for i in range(20):
            index = group * 20 + i
            symbol = f"60{index:04d}.SH"
            series = [
                round(
                    (5 + (i * 11 + 3 * group) % 41)
                    * (1 + (t - 10) * (group - 3) / 900 + math.sin(t * 0.54 + index) * 0.04),
                    2,
                )
                for t in range(len(sessions))
            ]
            prices[symbol] = series
            names[symbol] = f"{sector}{i + 1:02d}"
            for year in (2022, 2023, 2024):
                unit = 10000000
                assets = (400 + i * 5 + (year - 2022) * 7) * unit
                equity = assets * (70 - i) // 100
                profit = (33 + (i + year) % 5) * unit
                cfo = (35 + i % 4) * unit if i != 17 else -unit
                amounts = {
                    "assets": assets,
                    "liabilities": assets - equity,
                    "total_equity": equity,
                    "equity": equity,
                    "profit": profit,
                    "net_profit": profit,
                    "cfo": cfo,
                    "revenue": (305 + (year - 2022) * 7 + i) * unit,
                    "cost": 205 * unit,
                    "roic_pct": 9 + (index % 8),
                }
                for kind, fields in COLUMNS.items():
                    if year != 2024 and kind == "indicators":
                        continue
                    parsed.setdefault(f"quality_{kind}@{year}", {})[symbol] = {
                        "issuer": symbol,
                        "company_type": "通用",
                        "period_end": f"{year}-12-31",
                        "disclosed": f"{year + 1}-04-20",
                        "updated": f"{year + 1}-04-20",
                        **{k: str(amounts[k]) for k in fields},
                    }
            observations.append(
                Observation(
                    symbol=symbol,
                    industry=f"S{group}",
                    period_end=date(2024, 12, 31),
                    market_cap=Decimal((390 + 40 * i) * unit),
                    equity=Decimal(equity),
                    profit=Decimal(profit),
                    cfo=Decimal(cfo),
                )
            )
    valuation = []
    for scored in score_month(observations, trade_date=_DAY, excluded_industries=frozenset()):
        val = scored.model_dump(mode="json")
        val["evidence"] = {
            "industry": {
                "name": _SECTORS[int(val["observation"]["industry"][1:])],
                "provider": "fictional",
                "update_date": _DAY.isoformat(),
            },
            "annual": {
                k: {"status": "SAMPLE", "provider": "fictional"}
                for k in ("cfo", "profit", "equity")
            },
        }
        valuation.append(val)
    rows = []
    for index, (v, q) in enumerate(
        zip(valuation, score_quality(valuation, parsed, _DAY), strict=True)
    ):
        item = stock(q, v, parsed, _DAY)
        series = prices[q["symbol"]]
        item.update(
            {
                "id": f"DEMO{index + 1:03d}",
                "name": names[q["symbol"]],
                "altName": None,
                "labelBy": ["fictional"],
                "trading": "1",
                "price": series[-1],
                "series": series,
                "change": (series[-1] / series[-2] - 1) * 100,
                "pe": None,
                "pb": None,
                "cap": float(v["observation"]["market_cap"]),
                "flags": [],
                "marketBy": {},
            }
        )
        rows.append(item)
    return {
        "sample": True,
        "date": _DAY.isoformat(),
        "days": sessions,
        "asOf": _CLOCK,
        "period": "2024-12-31",
        "valuationAsOf": _CLOCK,
        "marketAsOf": _CLOCK,
        "tapeAsOf": _CLOCK,
        "status": "SAMPLE",
        "warnings": [],
        "refs": {},
        "policies": [VALUE_POLICY.version, POLICY["version"]],
        "stocks": rows,
        "sources": [],
    }
