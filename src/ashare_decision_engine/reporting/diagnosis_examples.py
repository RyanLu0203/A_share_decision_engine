"""Synthetic companion to the V1 sample. No market identifiers or provider calls."""

from __future__ import annotations

import math
from datetime import date, timedelta

from ashare_decision_engine.orchestration.diagnosis_market import Panel
from ashare_decision_engine.reporting.diagnosis_evidence import Row


def examples(base: Row) -> tuple[Panel, dict[str, Row]]:
    if base["sample"] is not True:
        raise ValueError("fictional data required")
    end = date.fromisoformat(base["date"])
    dates = sorted(
        (end - timedelta(days=i)).isoformat()
        for i in range(100)
        if (end - timedelta(days=i)).weekday() < 5
    )[-61:]
    quotes: dict[str, Row] = {d: {} for d in dates}
    details = {}
    names = {}
    for i, s in enumerate(base["stocks"]):
        sym, name = s["id"], s["name"]
        if not sym.startswith("DEMO"):
            raise ValueError("fictional ticker required")
        names[sym] = [name, "1"]
        start = s["series"][0]
        prices = [
            round(start * (1 + 0.05 * math.sin(k / 5 + i)), 2) for k in range(61 - len(s["series"]))
        ] + s["series"]
        for j, (day, price) in enumerate(zip(dates, prices, strict=True)):
            quotes[day][sym] = [str(price), str((price / prices[j - 1] - 1) * 100) if j else None]
        quotes[dates[-1]][sym].extend([str(10 + i % 17), "2", str(s["cap"]), name])
        bars = {
            day: dict(close_cny=str(price), amount_cny=str(72000000 + ((i + j) % 7) * 6000000))
            for j, (day, price) in enumerate(zip(dates[-20:], prices[-20:], strict=True))
        }
        details[sym] = dict(
            symbol=sym,
            trade_date=dates[-1],
            days=dates[-20:],
            decision_time=base["asOf"],
            policy="fictional",
            fields={
                "close_cny": {
                    "support": ["示例 A", "示例 B"],
                    "value": str(prices[-1]),
                    "provider": "示例 A",
                }
            },
            attempts=[],
            flow={
                day: {"main_net_cny": str(((i + j) % 9 - 4) * 1000000)}
                for j, day in enumerate(dates[-5:])
            },
            margin={
                d: dict(
                    values={"financing_balance_cny": str(200000000 + j * ((i % 3) - 1) * 5000000)}
                )
                for j, d in enumerate([dates[-5], dates[-2]])
            },
            bars=bars,
            conflicts={},
            missing=[],
            disclosures=[],
            status="SAMPLE",
            quote_status="SAMPLE",
            sha="sample",
            stock="sample",
            previews={},
            replaced=[],
            filled=[],
            withheld=[],
        )
    panel = Panel(
        "sample",
        dates[-1],
        dates,
        [],
        base["asOf"],
        quotes,
        names,
        {
            "chinabond" + dates[-1]: {"cn_10y_pct": "2.1", "cn_1y_pct": "1.7"},
            "chinabond" + dates[-6]: {"cn_10y_pct": "2.2"},
            "us_treasury" + dates[-2]: {"us_10y_pct": "4.1", "us_2y_pct": "4.0"},
        },
    )
    return panel, details


def example_charts(data: Row) -> dict[str, Row]:
    """Make visibly fictional OHLC only inside the explicit sample presentation."""
    import calendar

    from ashare_decision_engine.features.diagnosis_candles import Bar, pivot_levels

    if not data["sample"]:
        raise ValueError("only a fictional center may generate example prices")
    center = data["center"]
    days = center["market"]["days"]
    first = date.fromisoformat(days[0])
    output = {}

    def bar(stamp: str, op: float, cl: float) -> Bar:
        return [stamp, op, round(max(op, cl) * 1.012, 2), round(min(op, cl) * 0.988, 2), cl]

    def group(bars: list[Bar], size: int) -> list[Bar]:
        result: dict[str, list[Bar]] = {}
        for b in bars:
            result.setdefault(b[0][:size], []).append(b)
        return [
            [
                g[-1][0],
                g[0][1],
                max(b[2] for b in g),
                min(b[3] for b in g),
                g[-1][4],
            ]
            for g in result.values()
        ]

    for i, (sym, row) in enumerate(center["rows"].items()):
        if not sym.startswith("DEMO"):
            raise ValueError("cannot synthesize real stock candles")
        index = row["tech"]["index"]
        prices = [round(level * row["close"] / index[-1], 2) for level in index]
        daily = [bar(d, prices[max(0, j - 1)], prices[j]) for j, d in enumerate(days)]
        monthly = []
        prior = prices[0]
        for offset in range(1, 121):
            year, m = divmod(first.year * 12 + first.month - 1 - offset, 12)
            last = date(year, m + 1, calendar.monthrange(year, m + 1)[1])
            op = round(prices[0] * (1 + 0.12 * math.sin(i + offset / 4) + 0.003 * offset), 2)
            monthly.append(bar(last.isoformat(), op, prior))
            prior = op
        monthly = monthly[::-1] + group(daily, 7)
        periods = {"day": daily, "month": monthly, "year": group(monthly, 4)}
        output[sym] = {
            k: dict(
                bars=bars,
                attribution=["sample"] * len(bars),
                available=len(bars),
                levels=pivot_levels(bars),
                current=True,
                skipped=[],
            )
            for k, bars in periods.items()
        }
    return output
