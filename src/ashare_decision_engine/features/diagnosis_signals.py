"""Cross-sectional research measurements. No transport, trades, forecasts, or historical signals."""

from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import fmean, median
from typing import TYPE_CHECKING, Any

from ashare_decision_engine.features.valuation import Observation, score_month

if TYPE_CHECKING:
    from ashare_decision_engine.orchestration.diagnosis_market import Panel

type Row = dict[str, Any]
MIN_PEERS = 10
MIN_COVERAGE = 0.8
MARKET_GAP = 2.0


def _pct_rank(items: dict[str, float], minimum: int = MIN_PEERS) -> dict[str, float]:
    """Empirical percentiles on [0,100], with ties sharing the same midrank."""
    numbers = sorted(items.values())
    if len(numbers) < minimum:
        return {}
    return {
        k: 50 * (bisect_left(numbers, x) + bisect_right(numbers, x) - 1) / (len(numbers) - 1)
        for k, x in items.items()
    }


def growth(row: Row) -> tuple[float, float] | None:
    """Most recent full-year revenue growth and symmetric net-income change, both in pp."""
    if row["status"] == "EXCLUDED" or len(row["annual"]) < 2:
        return None
    a, b = row["annual"][-2:]
    r0, r1 = a["revenue"], b["revenue"]
    p0, p1 = a["net_profit"], b["net_profit"]
    if (
        None in (r0, r1, p0, p1)
        or r0 <= 0
        or r1 < 0
        or abs(p1) + abs(p0) == 0
        or a["year"] + 1 != b["year"]
    ):
        return None
    return (100 * (r1 / r0 - 1), 200 * (p1 - p0) / (abs(p0) + abs(p1)))


def technical(changes: list[float | None]) -> Row | None:
    """A return-linked index, not a reconstructed adjusted close or execution price."""
    if len(changes) != 61 or any(v is None for v in changes[1:]):
        return None
    series = [100.0]
    for v in changes[1:]:
        if v is None or not math.isfinite(v) or not -100 < v < 10000:
            raise ValueError("invalid price change")
        series.append(series[-1] * (1 + v / 100))
    end = series[-1]
    ma5, ma20, ma60 = (fmean(series[-n:]) for n in (5, 20, 60))
    prior = fmean(series[-25:-5])
    return5 = 100 * (end / series[-6] - 1)
    momentum = 100 * (end / series[-21] - 1)
    exposure = 100 * (end / ma20 - 1)
    deltas = [a - b for a, b in zip(series[-14:], series[-15:-1], strict=True)]
    movement = sum(abs(d) for d in deltas)
    rsi = 100 * sum(max(d, 0) for d in deltas) / movement if movement else None
    checks = [end >= ma20, ma5 >= ma20, ma20 > prior, end >= ma60, return5 > 0]
    prev_above = series[-2] >= fmean(series[-21:-1])
    return dict(
        index=[round(v, 5) for v in series],
        ma5=ma5,
        ma20=ma20,
        ma60=ma60,
        previous20=prior,
        score=20 * sum(checks),
        checks=checks,
        return5=return5,
        return20=momentum,
        return60=end - 100,
        stretch=exposure,
        drawdown=100 * (end / max(series[-20:]) - 1),
        rsi=rsi,
        crossed=not prev_above and checks[0],
        lost=prev_above and not checks[0],
        aboveEarlier=series[-6] >= prior,
    )


def _market(rows: list[Row], panel: Panel) -> Row:
    tech = [r["tech"] for r in rows if r["tech"]]
    quoted = [r["daily"] for r in rows if r["daily"] is not None]
    positives = [r["pe"] for r in rows if r["pe"] is not None and r["pe"] > 0]
    valid = len(tech) >= len(rows) * MIN_COVERAGE and len(tech) >= MIN_PEERS
    pe = median(positives) if len(positives) >= MIN_PEERS else None

    def rate(source: str, index: int, field: str) -> float | None:
        val = panel.rates.get(source + panel.days[index], {}).get(field)
        return None if val is None else float(val)

    cn = rate("chinabond", -1, "cn_10y_pct")
    lag = rate("chinabond", -6, "cn_10y_pct")
    gap = 100 / pe - cn if cn is not None and pe is not None else None
    b20 = 100 * fmean(t["checks"][0] for t in tech) if valid else None
    b60 = 100 * fmean(t["checks"][3] for t in tech) if valid else None
    past = 100 * fmean(t["aboveEarlier"] for t in tech) if valid else None
    up = 100 * sum(v > 0 for v in quoted) / len(quoted) if len(quoted) >= MIN_PEERS else None
    issues = []
    if not valid:
        issues.append(f"市场走势覆盖不足 {len(tech)} / {len(rows)} 家")
    if pe is None:
        issues.append(f"正市盈率样本低于 {MIN_PEERS} 家")
    for observation, day in ((cn, panel.day), (lag, panel.days[-6])):
        if observation is None:
            issues.append(f"未取得中债 10 年期收益率 {day}")
    score = None
    if valid and None not in (b20, b60, gap, cn, lag):
        assert (
            b20 is not None
            and b60 is not None
            and gap is not None
            and cn is not None
            and lag is not None
        )
        score = 0.4 * b20 + 0.3 * b60 + 15 * (gap >= MARKET_GAP) + 15 * (cn <= lag)
    return dict(
        day=panel.day,
        days=panel.days,
        complete=len(tech),
        total=len(rows),
        quoted=len(quoted),
        breadth20=b20,
        breadth60=b60,
        priorBreadth=past,
        dailyUp=up,
        positivePE=pe,
        peN=len(positives),
        cn=cn,
        cnPrior=lag,
        cnShort=rate("chinabond", -1, "cn_1y_pct"),
        gap=gap,
        us=rate("us_treasury", -2, "us_10y_pct"),
        usShort=rate("us_treasury", -2, "us_2y_pct"),
        score=score,
        issues=issues,
        median20=median(t["return20"] for t in tech) if valid else None,
    )


def _sectors(grouped: dict[str, list[Row]]) -> dict[str, Row]:
    stats: dict[str, Row] = {}
    for key, rows in grouped.items():
        growth_rows = {r["symbol"]: r["growthPair"] for r in rows if r["growthPair"] is not None}
        revs = {k: pair[0] for k, pair in growth_rows.items()}
        profits = {k: pair[1] for k, pair in growth_rows.items()}
        ranks = _pct_rank(revs)
        ranks2 = _pct_rank(profits)
        for row in rows:
            s = row["symbol"]
            row["growth"] = (ranks[s] + ranks2[s]) / 2 if s in ranks else None
        tech = [r["tech"] for r in rows if r["tech"]]
        sufficient = len(tech) >= max(MIN_PEERS, len(rows) * MIN_COVERAGE) and key != "--"
        stats[key] = dict(
            count=len(rows),
            valid=len(tech),
            growthN=len(growth_rows),
            revenue=median(revs.values()) if ranks else None,
            profit=median(profits.values()) if ranks else None,
            breadth=100 * fmean(t["checks"][0] for t in tech) if sufficient else None,
            median20=median(t["return20"] for t in tech) if sufficient else None,
        )

    def order(key: str) -> dict[str, float]:
        return _pct_rank({k: v[key] for k, v in stats.items() if v[key] is not None}, 3)

    r, p, m = order("revenue"), order("profit"), order("median20")
    for k, v in stats.items():
        v["climate"] = (r[k] + p[k]) / 2 if k in r and k in p else None
        v["momentum"] = (m[k] + v["breadth"]) / 2 if k in m else None
    return stats


def _normalized(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name).upper().split())


def _daily_row(base: Row, panel: Panel) -> Row:
    sym = base["id"]
    trail = [panel.prices[d].get(sym, [None, None]) for d in panel.days]
    last = panel.prices[panel.day].get(sym, [None] * 6)
    fields = [float(v) if v is not None else None for v in last[:5]]
    close, change, pe, pb, cap = fields
    corr = panel.names.get(sym)
    name = last[5]
    issues = []
    if not name:
        issues.append(f"东方财富缺少证券简称 {panel.day}")
    if not corr:
        issues.append(f"BaoStock 缺少简称与交易状态 {panel.day}")
    if not base["name"]:
        issues.append("缺少月末简称")
    if (
        name
        and corr
        and base["name"]
        and len({_normalized(name), _normalized(corr[0]), _normalized(base["name"])}) != 1
    ):
        issues.append(f"证券简称不一致 · 月末 {base['name']} · 东方财富 {name} · BaoStock {corr[0]}")
    if close is None or change is None:
        issues.append("当日行情不全")
    risk_label = any(
        re.search(r"^(?:[NS]?[*]?ST|退)|退市|退$", _normalized(label))
        for label in (name, corr[0] if corr else None)
        if label
    )
    if risk_label:
        issues.append("当期简称含风险标识")
    if corr and corr[1] != "1":
        issues.append("当期交易状态异常")
    changes = [float(v[1]) if v[0] is not None and v[1] is not None else None for v in trail]
    tech = technical(changes) if trail[0][0] is not None else None
    return dict(
        symbol=sym,
        close=close,
        daily=change,
        pe=pe,
        pb=pb,
        cap=cap,
        last20=[float(r[0]) if r[0] is not None else None for r in trail[-20:]],
        recentChanges=changes[-5:],
        currentName=name,
        issues=issues,
        riskLabel=risk_label,
        suspended=bool(corr and corr[1] != "1"),
        growthPair=growth(base),
        tech=tech,
    )


def compute(
    stocks: list[Row], panel: Panel, originals: dict[str, Observation], excluded: frozenset[str]
) -> Row:
    """Reprice the fixed monthly universe at the new capitalization. No backfill."""
    sample = panel.digest == "sample" and not originals
    if len(panel.days) != 61 or not stocks or (not sample and len(stocks) != len(originals)):
        raise ValueError("invalid research universe")
    rows: dict[str, Row] = {}
    sectors: dict[str, list[Row]] = defaultdict(list)
    observations = []
    for base in stocks:
        s = base["id"]
        if s in rows:
            raise ValueError("duplicate ticker")
        r = _daily_row(base, panel)
        rows[s] = r
        sectors[base["industry"]].append(r)
        if sample:
            if not s.startswith("DEMO"):
                raise ValueError("nonfictional ticker")
            r.update(
                valuation=100 * base["blend3"] if base["blend3"] is not None else None,
                position=base["rank"],
                peers=base["count"],
                selected=base["selected"],
                factors=[
                    100 * base["factors"][k] if base["factors"][k] is not None else None
                    for k in ("bp", "ep", "cfo_p")
                ],
            )
            continue
        obs = originals[s]
        if obs.symbol != s or (obs.industry or "--") != base["industry"]:
            raise ValueError("mixed monthly and daily scopes")
        fields = panel.prices[panel.day].get(s, [None] * 6)
        cap = Decimal(fields[4]) if fields[4] is not None else None
        observations.append(obs.model_copy(update={"market_cap": cap}))
    priced = (
        score_month(
            observations, trade_date=date.fromisoformat(panel.day), excluded_industries=excluded
        )
        if observations
        else ()
    )
    for value in priced:
        x = value.ranking
        f = value.factors
        rows[value.observation.symbol].update(
            valuation=float(x.blend3 * 100) if x else None,
            position=x.blend3_position if x else None,
            peers=x.peers if x else None,
            selected=x.blend3_selected if x else False,
            factors=[float(z) * 100 if z is not None else None for z in (f.bp, f.ep, f.cfo_p)],
        )
    return dict(market=_market(list(rows.values()), panel), sectors=_sectors(sectors), rows=rows)
