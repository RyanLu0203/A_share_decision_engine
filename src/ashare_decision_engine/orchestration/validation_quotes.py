"""Source-only read access to the shared unadjusted tape. No personal journal or instructions."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from ashare_decision_engine.data.providers import paper_prices
from ashare_decision_engine.orchestration import paper_quotes, stock_requests
from ashare_decision_engine.orchestration.diagnosis_market import Panel
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report


def _load(root: Path, panel: Panel, code: str, key: str, at: datetime | None) -> Row:
    row = paper_quotes.load(root, panel, code, key)
    if at is not None and datetime.fromisoformat(row["observed"]) > at:
        raise ValueError("future market inputs")
    return row


def quote(panel: Panel, row: Row, day: str) -> Row:
    """Use raw opens only for performance. The 20-day capacity is sealed at the previous close."""
    j = panel.days.index(day)
    if j < 1:
        raise ValueError("missing previous trading day")
    prev = panel.days[j - 1]
    mark = paper_quotes.bar(panel, row, prev, day)
    prices = panel.prices[prev].get(row["symbol"])
    if prices and prices[0] is not None and paper_quotes.fen(prices[0]) != mark["prior"]:
        raise ValueError("prior close revised")
    native = row["feeds"][paper_prices.NATIVE]["quotes"]
    window = panel.days[max(0, j - 19) : j + 1]
    values = [Decimal(native[d]["amount"]) for d in window if d in native]
    adv = float(sum(values) / 20) if len(values) == 20 else None
    return dict(**mark, meanAmount=adv)


def capture(
    root: Path, panel: Panel, codes: list[str], days: list[str], emit: Callable[[Row], None]
) -> dict[str, str]:
    """Reuse complete same-panel evidence, never repair an already issued signal."""
    candidates: dict[str, list[tuple[str, str]]] = {code: [] for code in codes}
    for path in (root / paper_quotes.GROUP).glob("*.json"):
        item = read_report(root, paper_quotes.GROUP, path.stem)
        if item["panel"] == panel.digest and item["symbol"] in candidates:
            candidates[item["symbol"]].append((item["observed"], path.stem))
    result = {}
    for code in codes:
        for _, key in sorted(candidates[code]):
            try:
                row = _load(root, panel, code, key, None)
                for day in days:
                    quote(panel, row, day)
            except ValueError:
                continue
            result[code] = key
            break
    missing = [c for c in codes if c not in result]
    result.update(
        stock_requests.collect(
            missing, lambda code, send: paper_quotes.capture(root, panel, code, send), emit
        )
    )
    ordered = {c: result[c] for c in codes}
    for code, key in ordered.items():
        emit(dict(stage="VALIDATION_QUOTES", symbol=code, receipt=key, day=panel.day))
    return ordered


def read(
    root: Path, panel: Panel, keys: dict[str, str], days: list[str], at: datetime
) -> tuple[Row, Row]:
    tapes = {c: _load(root, panel, c, k, at) for c, k in keys.items()}
    bars = {d: {c: quote(panel, tape, d) for c, tape in tapes.items()} for d in days}
    citations = {
        c: dict(receipt=keys[c], attempts=t["attempts"], observed=t["observed"])
        for c, t in tapes.items()
    }
    return bars, citations
