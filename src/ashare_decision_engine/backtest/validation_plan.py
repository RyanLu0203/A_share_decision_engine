"""Precommitted public comparison rules. They cannot create personal paper instructions."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.backtest import joint_account
from ashare_decision_engine.backtest.validation_metrics import CAPITAL
from ashare_decision_engine.backtest.validation_regime import VERSION as REGIME
from ashare_decision_engine.features.diagnosis_zones import CONFIG
from ashare_decision_engine.features.entry_conditions import RULES

type Row = dict[str, Any]
ZONE = ZoneInfo("Asia/Shanghai")
VERSION = "c-r6-validation.v2.1"
SLOTS = 5
COSTS = (1, 2)
BASES = ("C", "R6")
VARIANTS = ("", "_TECH", "_NEWS", "_TECH_NEWS", "_ENTER")
ARMS = tuple(base + extra for base in BASES for extra in VARIANTS)
# Separate news effects conditional on timing, and timing effects conditional on news.
PAIRS = (
    *tuple(
        (base + left, base + right)
        for base in BASES
        for left, right in (
            ("_TECH", ""),
            ("_NEWS", ""),
            ("_TECH_NEWS", ""),
            ("_TECH_NEWS", "_TECH"),
            ("_TECH_NEWS", "_NEWS"),
            ("_ENTER", ""),
        )
    ),
    ("R6", "C"),
)
COOLDOWN = 3
EVENT_SESSIONS = 3
HORIZONS = (3, 5, 10, 20)
PROTOCOL = dict(
    version=VERSION,
    capital=CAPITAL,
    slots=SLOTS,
    arms=list(ARMS),
    exploratory=["C_ENTER", "R6_ENTER"],
    costs=list(COSTS),
    pairs=[list(p) for p in PAIRS],
    regime=REGIME,
    technical=CONFIG,
    cutoff="09:15 Asia/Shanghai",
    universe="public-main-board-c.v1",
    cash="zero",
    newsWeight=0,
    news="first-structured-same-panel.v1",
    newsPause=COOLDOWN,
    eventSessions=EVENT_SESSIONS,
    eventControls="same-signal-lower-direction-same-industry.v1",
    eventRanking="direction-per-unique-event.v1",
    pause="negative-major-new-notice-or-securities-media-no-add",
    execution="joint-account-open.v1",
    lot=joint_account.LOT,
    commission=joint_account.COMMISSION,
    minimum=joint_account.MIN_COMMISSION,
    slippage=joint_account.SLIPPAGE,
    participation=joint_account.PARTICIPATION,
    taxSell=0.0005,
    valuationClock="close",
    maxAge=RULES["maxMonthAge"],
    controls="research-only",
    missingSignal="mark-without-new-positions",
    missingNews="baseline-unchanged-no-attribution",
    commonRisk="veto-exit-other-incomplete-block-add",
    unfilled="open-once-retry-cuts-and-exits",
    pausedEntry="retry-only-while-eligible",
    horizons=list(HORIZONS),
    monthly="first-available-close-no-backfill",
)


def deadline(day: str) -> datetime:
    return datetime.combine(date.fromisoformat(day), time(9, 15), tzinfo=ZONE)


def roster(stocks: list[Row]) -> list[Row]:
    """C selects by value rank after hard checks. Continuous quality scores never order C."""
    sectors: dict[str, list[Row]] = defaultdict(list)
    seen = set()
    for s in stocks:
        code = s["id"]
        if code in seen:
            raise ValueError("duplicate monthly security")
        seen.add(code)
        if s.get("blend3") is None:
            continue
        industry = s["industry"]
        if (
            not industry
            or industry == "--"
            or industry.startswith("J")
            or not (
                (code.startswith("00") and code.endswith(".SZ"))
                or (code.startswith("60") and code.endswith(".SH"))
            )
        ):
            continue
        if not 0 <= s["blend3"] <= 1 or type(s["rank"]) is not int or s["rank"] < 1:
            raise ValueError("invalid C value rank")
        sectors[industry].append(s)
    ordered = sorted(sectors, key=lambda k: (-len(sectors[k]), k))
    out = []
    for name in ordered[:SLOTS]:
        pool = sectors[name]
        n = len(pool)
        if n < RULES["minPeers"] or any(s["count"] != n or s["rank"] > n for s in pool):
            raise ValueError("incomplete C peer set")
        eligible = [
            s
            for s in pool
            if s["selected"] is True
            and s["status"] == "PASS"
            and not s["flags"]
            and s["rank"] <= n // 5
            and s["trading"] == "1"
            and s["name"]
            and s["price"]
            and s["price"] > 0
            and all(s["checks"].get(k) is True for k in ("cfo", "accruals", "leverage"))
        ]
        pick = min(eligible, key=lambda s: (s["rank"], s["id"]), default=None)
        out.append(
            dict(
                industry=name,
                count=n,
                symbol=pick["id"] if pick else None,
                name=pick["name"] if pick else None,
                rank=pick["rank"] if pick else None,
                value=pick["blend3"] if pick else None,
            )
        )
    if not out:
        raise ValueError("no verifiable monthly industries")
    return out


def codes(plan: list[Row]) -> list[str]:
    return [s["symbol"] for s in plan if s["symbol"] is not None]


def technical(prices: Row, zones: Row, day: str, previous: str) -> Row:
    flags = zones.get("researchFlags", {}).get("combined", {})
    valid = (
        zones.get("available")
        and zones["asOf"] == day
        and zones["frozenAt"] == previous
        and prices["asOf"] == day
        and not prices["provisional"]
        and prices["coverage"] >= CONFIG["warmup"]
        and all(type(flags.get(k)) is bool for k in ("enter", "exit"))
        and all(
            zones.get(k) is not None and isfinite(zones[k])
            for k in ("volumeRatio", "obvChange", "ma20", "ma60", "adx")
        )
    )
    if not valid:
        return dict(available=False, enter=None, exit=None)
    return dict(
        available=True,
        **flags,
        **{
            k: zones[k]
            for k in (
                "price",
                "ma20",
                "ma60",
                "volumeRatio",
                "obvChange",
                "adx",
                "plusDI",
                "minusDI",
                "breakout",
                "bounce",
                "below",
                "frozenAt",
                "support",
                "resistance",
            )
        },
    )
