"""Observable fiscal-year EV and cash-generation evidence. No target price or timing weight."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import date
from math import isclose, isfinite
from statistics import median
from typing import Any

type Row = dict[str, Any]
POLICY: Row = dict(
    version="enterprise-bridge.fy.v1",
    sourceFamilies=1,
    minOtherPeers=5,
    cnyTolerance=5,
    relativeTolerance=0.00001,
    cashHaircut=0.20,
    weight=0,
)
DEBT = ("short", "long", "bonds", "shortBonds", "due", "lease")
DA = ("fixed", "intangible", "deferred", "rightUse")
META = {"published", "updated", "org", "type"}


def near(a: float, b: float) -> bool:
    return isclose(a, b, rel_tol=POLICY["relativeTolerance"], abs_tol=POLICY["cnyTolerance"])


def _income(row: Row, errors: list[str]) -> Row:
    faults = []
    ebit = da = None
    if all(row.get(k) is not None for k in ("pretax", "interestCost", "interestIncome")):
        # The same EBIT convention must be reproducible from the separately published
        # per-share measure. Do not silently switch to another vendor's operating profit.
        ebit = row["pretax"] + row["interestCost"] - row["interestIncome"]
        if row.get("perEbit") is None or not row.get("shares"):
            faults.append("NO_EBIT_CHECK")
        elif row["shares"] <= 0 or not near(ebit, row["perEbit"] * row["shares"]):
            faults.append("EBIT_CONFLICT")
    else:
        faults.append("MISSING_INTEREST")
    fixed = row.get("fixed")
    other = row.get("altFixed")
    if fixed is not None and other is not None and not near(fixed, other):
        faults.append("DEPRECIATION_CONFLICT")
    if all(row.get(k) is not None and row[k] >= 0 for k in DA):
        da = sum(row[k] for k in DA)
    else:
        faults.append("MISSING_DA")
    if (
        row.get("profit") is None
        or row.get("cashProfit") is None
        or not near(row["profit"], row["cashProfit"])
    ):
        faults.append("EARNINGS_CONFLICT")
    errors.extend(faults)
    return dict(
        ebit=ebit,
        da=da,
        ebitda=ebit + da if ebit is not None and da is not None and not faults else None,
    )


def _claims(x: Row, cap: float | None, errors: list[str]) -> Row:
    debt = minority = ev = None
    money = x.get("cash")
    if cap is None or not isfinite(cap) or cap <= 0:
        errors.append("NO_MARKET_CAP")
    if money is None or money < 0:
        errors.append("NO_CASH")
    if x.get("assets") is not None and x["assets"] > 0 and x.get("debtPct") is not None:
        computed = x["assets"] * x["debtPct"] / 100
        # Use only the disclosed components. A null caption isn't a zero observation.
        # The independently *calculated* total is required when captions are absent.
        known = [x[k] for k in DEBT if x.get(k) is not None]
        if computed < 0 or any(v < 0 for v in known) or not near(sum(known), computed):
            errors.append("DEBT_CONFLICT")
        else:
            debt = sum(known)
    else:
        errors.append("NO_DEBT_CHECK")
    if x.get("equity") is not None and x.get("parent") is not None:
        minority = x["equity"] - x["parent"]
        if (x.get("minority") is not None and not near(minority, x["minority"])) or minority < 0:
            errors.append("MINORITY_CONFLICT")
    else:
        errors.append("NO_EQUITY")
    claims = x.get("instruments")
    sub = sum(x[k] for k in ("preferred", "perpetual") if x.get(k) is not None)
    if (
        sub < 0
        or (claims is not None and claims < 0)
        or sub > (claims or 0) + POLICY["cnyTolerance"]
    ):
        errors.append("EQUITY_CLAIM_CONFLICT")
    if not errors and cap is not None and debt is not None and minority is not None:
        # Annual carrying amounts are imperfect market value proxies. When there is no
        # caption, publish a clearly conditional scenario and never certify it as exact.
        ev = cap + debt + minority + (claims or 0) - money
        if ev <= 0:
            errors.append("NONPOSITIVE_EV")
    return dict(cap=cap, cash=money, debt=debt, minority=minority, otherClaims=claims, ev=ev)


def bridge(stock: Row, market: Row, source: Row, period: date, cutoff: date) -> Row:
    if cutoff < period:
        raise ValueError("future fiscal period")
    if (stock.get("industry") or "").startswith("J") or any(
        x and x.get("type") != "通用" for x in source.values()
    ):
        return dict(state="EXCLUDED", issues=["FINANCIAL"])
    if not all(source.get(k) for k in ("balance", "income", "cash", "check")):
        return dict(state="MISSING", issues=["MISSING_TABLE"])
    if len({v["org"] for v in source.values()}) != 1:
        return dict(state="HELD", issues=["ISSUER_CONFLICT"])
    releases = [d for r in source.values() for d in (r["published"], r["updated"])]
    if not all(d and period.isoformat() < d <= cutoff.isoformat() for d in releases):
        return dict(state="HELD", issues=["DATE_UNAVAILABLE"])
    x: Row = {
        k: float(v) if v is not None else None
        for r in source.values()
        for k, v in r.items()
        if k not in META
    }
    if not all(isfinite(n) for n in x.values() if n is not None):
        raise ValueError("non-finite amounts")
    issues: list[str] = []
    conditions: list[str] = []
    fiscal: Row = next((r for r in stock["annual"] if r["year"] == period.year), {})
    for name, k in (
        ("assets", "assets"),
        ("equity", "parent"),
        ("net_profit", "profit"),
        ("cfo", "cfo"),
        ("revenue", "revenue"),
    ):
        if (
            fiscal.get(name) is not None
            and x.get(k) is not None
            and not near(fiscal[name], float(x[k]))
        ):
            issues.append("BASE_CONFLICT")
            break
    if not fiscal:
        conditions.append("NO_MONTHLY_COMPARISON")
    if x.get("instruments") is None:
        conditions.append("NO_OTHER_CLAIMS_ASSUMED")
    if x.get("interestCost") is not None and (x["interestCost"] or 0) < 0:
        conditions.append("NEGATIVE_INTEREST")
    cap = market.get("cap")
    numer = _claims(x, cap, issues)
    denom = _income(x, issues)
    ev = numer["ev"]
    ebit = denom["ebit"]
    ebitda = denom["ebitda"]
    if ebitda is not None and ebitda <= 0:
        issues.append("NONPOSITIVE_EBITDA")
    cfo, capex = x.get("cfo"), x.get("capex")
    fcf = cfo - capex if cfo is not None and capex is not None and capex >= 0 else None
    healthy = not issues and ev is not None and ev > 0 and ebitda is not None and ebitda > 0
    recurring = x.get("recurring")
    parent_profit = x.get("attributable")
    return dict(
        state="OBSERVED_PROXY" if healthy else "HELD",
        issues=issues,
        conditions=conditions,
        org=source["balance"]["org"],
        latest=max(releases),
        **numer,
        **denom,
        multiple=ev / ebitda if healthy else None,
        ebitMultiple=ev / ebit if healthy and ebit and ebit > 0 else None,
        sensitivity=(ev + POLICY["cashHaircut"] * numer["cash"]) / ebitda if healthy else None,
        roic=x.get("roicPct"),
        cfo=cfo,
        capex=capex,
        freeCash=fcf,
        cashYield=100 * fcf / cap
        if fcf is not None and cap and cap > 0 and "BASE_CONFLICT" not in issues
        else None,
        recurringPct=100 * recurring / parent_profit
        if recurring is not None and parent_profit and parent_profit > 0
        else None,
        components={
            k: x.get(k)
            for k in (
                *DEBT,
                *DA,
                "interestCost",
                "interestIncome",
                "pretax",
                "perEbit",
                "debtPct",
                "preferred",
                "perpetual",
            )
        },
    )


def panel(stocks: list[Row], market: Row, tables: Row, period: date, day: date) -> Row:
    results: Row = {}
    industries: dict[str, list[float]] = defaultdict(list)
    for stock in stocks:
        symbol = stock["id"]
        if symbol in results:
            raise ValueError("duplicate issuer")
        source = {k: v.get(symbol) for k, v in tables.items()}
        row = bridge(stock, market[symbol], source, period, day)
        results[symbol] = row
        if row.get("multiple") and stock["industry"]:
            industries[stock["industry"]].append(row["multiple"])
    for stock in stocks:
        row = results[stock["id"]]
        multiple = row.get("multiple")
        if not multiple or not stock["industry"]:
            continue
        peers = sorted(industries[stock["industry"]])
        peers.remove(multiple)
        row.update(peers=len(peers), peerMedian=None, cheaperPct=None)
        if len(peers) >= POLICY["minOtherPeers"]:
            below = bisect_left(peers, multiple)
            above = bisect_right(peers, multiple)
            row.update(
                peerMedian=median(peers), cheaperPct=100 * (1 - (below + above) / (2 * len(peers)))
            )
    return dict(
        policy=POLICY,
        day=day.isoformat(),
        rows=results,
        counts=dict(Counter(x["state"] for x in results.values())),
        peerCoverage=sum(x.get("peerMedian") is not None for x in results.values()),
    )
