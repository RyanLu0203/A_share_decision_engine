"""Recent filings as independently dated, unweighted research evidence."""

from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import Decimal, localcontext
from typing import Any

type Row = dict[str, Any]
type Cell = dict[str, str | None]
type Book = dict[tuple[str, str], dict[str, Cell]]
_KINDS = ("income", "cash", "balance")
_CASH = ("revenue", "profit", "cfo")
_CHECKS = {"profit": "check_profit", "cfo": "check_cash"}


def periods(day: date) -> tuple[date, ...]:
    """Inspect open reporting seasons as well as the latest season already due."""
    ends = []
    for y in range(day.year, day.year - 2, -1):
        for period, due in (
            (date(y, 12, 31), date(y + 1, 4, 30)),
            (date(y, 9, 30), date(y, 10, 31)),
            (date(y, 6, 30), date(y, 8, 31)),
            (date(y, 3, 31), date(y, 4, 30)),
        ):
            if period < day:
                ends.append(period)
                if due < day:
                    return tuple(ends)
    raise ValueError("no completed fiscal period")


def legs(period: date) -> tuple[date, ...]:
    prior = period.replace(year=period.year - 1)
    if period.month == 12:
        return period, prior
    return period, prior, date(prior.year, 12, 31)


def schedule(day: date) -> dict[str, tuple[str, date]]:
    jobs = {}
    for end in periods(day):
        for period in legs(end):
            for kind in ("income", "check_profit", "cash", "check_cash", "balance"):
                if kind != "balance" or period == end:
                    jobs[f"{kind}@{period}"] = (kind, period)
    return jobs


def _usable(cell: Cell, cutoff: str, *, check: bool = False) -> bool:
    notice, update = cell["notice"], cell["update"]
    return bool(notice and notice < cutoff and (check or (update and notice <= update < cutoff)))


def _point(book: Book, end: str, symbol: str, cutoff: str, *, balance: bool) -> Row:
    """Never use an undated check as a substitute for a dated CNY amount."""
    issues: list[str] = []
    cells = {}
    for kind in (*_KINDS, *_CHECKS.values()):
        if not balance and kind == "balance":
            continue
        cell = book.get((kind, end), {}).get(symbol)
        if cell and _usable(cell, cutoff, check=kind in _CHECKS.values()):
            cells[kind] = cell
        elif cell:
            issues.append(f"{kind}:DATE")
    sources = {k: [v["notice"], v["update"]] for k, v in cells.items()}
    ids = {v["issuer"] for k, v in cells.items() if k in _KINDS}
    types = {v["type"] for k, v in cells.items() if k in _KINDS and v["type"]}
    amounts: dict[str, str | None] = {}
    matches = []
    if len(ids) > 1 or len(types) > 1:
        issues.append("IDENTITY")
    elif ids:
        for field in _CASH:
            kind = "cash" if field == "cfo" else "income"
            amount = cells.get(kind, {}).get(field)
            check = cells.get(_CHECKS.get(field, ""))
            if amount is not None and check and check[field] is not None:
                if check["issuer"] not in ids or Decimal(str(check[field])) != Decimal(amount):
                    issues.append(field + ":CONFLICT")
                    amount = None
                else:
                    matches.append(field)
            amounts[field] = amount
        if balance and "balance" in cells:
            b = cells["balance"]
            values = [b[x] for x in ("assets", "liabilities", "total_equity", "equity")]
            if None not in values:
                assets, liabilities, total, equity = (Decimal(str(v)) for v in values)
                if (
                    assets > 0
                    and liabilities >= 0
                    and abs(assets - liabilities - total) <= Decimal("0.02")
                ):
                    amounts["equity"] = str(equity)
                    amounts["debtPct"] = str((liabilities / assets * 100).quantize(Decimal("0.01")))
                else:
                    issues.append("BALANCE")
    return dict(
        period=end,
        issuer=next(iter(ids)) if len(ids) == 1 else None,
        companyType=next(iter(types)) if len(types) == 1 else None,
        disclosed=sources,
        amounts=amounts,
        matches=matches,
        issues=issues,
        present=bool(ids),
    )


def _ratio(numerator: Any, denominator: Any, *, growth: bool = False) -> float | None:
    if numerator is None or denominator is None or Decimal(str(denominator)) <= 0:
        return None
    value = Decimal(str(numerator)) / Decimal(str(denominator))
    return round(float((value - 1) * 100 if growth else value), 4)


def _combine(points: list[Row], cap: float | None) -> Row:
    now, before, *annual = points
    a, b = now["amounts"], before["amounts"]
    same = len({p["issuer"] for p in points}) == 1 and now["issuer"] is not None
    same = same and len({p["companyType"] for p in points if p["companyType"]}) <= 1
    issues = []
    if not same:
        issues.append("INCOMPARABLE")
    ttm: Row = {}
    yoy: Row = {}
    for k in _CASH:
        yoy[k] = _ratio(a.get(k), b.get(k), growth=True) if same else None
        if not annual:
            ttm[k] = a.get(k)
        elif same and all(p["amounts"].get(k) is not None for p in points):
            ttm[k] = format(Decimal(annual[0]["amounts"][k]) + Decimal(a[k]) - Decimal(b[k]), "f")
        else:
            ttm[k] = None
    if ttm["cfo"] is not None and Decimal(ttm["cfo"]) < 0:
        issues.append("NEGATIVE_CFO")
    if ttm["profit"] is not None and Decimal(ttm["profit"]) <= 0:
        issues.append("NONPOSITIVE_PROFIT")
    if a.get("equity") is not None and Decimal(a["equity"]) <= 0:
        issues.append("NONPOSITIVE_EQUITY")
    price = cap if cap is not None and cap > 0 else None
    return dict(
        period=now["period"],
        points=points,
        ttm=ttm,
        yoy=yoy,
        pe=_ratio(price, ttm["profit"]),
        pb=_ratio(price, a.get("equity")),
        pcf=_ratio(price, ttm["cfo"]),
        issues=issues,
        complete=None not in ttm.values() and a.get("equity") is not None,
    )


def snapshot(day: date, book: Book, stocks: dict[str, Row]) -> Row:
    """Recompute against the exact EOD market cap. Research only, never PIT training."""
    cutoff = day.isoformat()
    ends = periods(day)
    rows = {}
    with localcontext() as ctx:
        ctx.prec = 48
        for symbol, daily in stocks.items():
            for end in ends:
                current = _point(book, end.isoformat(), symbol, cutoff, balance=True)
                if not current["present"]:
                    continue
                points = [current] + [
                    _point(book, d.isoformat(), symbol, cutoff, balance=False)
                    for d in legs(end)[1:]
                ]
                rows[symbol] = _combine(points, daily["cap"])
                break
    return dict(
        day=cutoff,
        targets=[d.isoformat() for d in ends],
        rows=rows,
        byPeriod=dict(Counter(r["period"] for r in rows.values())),
        complete=sum(r["complete"] for r in rows.values()),
        missing=len(stocks) - len(rows),
        weight=0,
    )
