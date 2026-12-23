"""Verify the technical price basis by walking backwards from the unadjusted close."""

from __future__ import annotations

from math import isclose, isfinite
from typing import Any

from ashare_decision_engine.features.diagnosis_prices import PRICE_POLICY

type Row = dict[str, Any]
ERROR = "technical adjustment basis mismatch"


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError(ERROR)


def _positive(value: Any) -> float:
    _require(type(value) in (float, int) and isfinite(value) and value > 0)
    return float(value)


def _same(value: Any, target: float) -> None:
    _require(isclose(_positive(value), target, rel_tol=1e-10, abs_tol=1e-9))


def _audit(chart: Row, prices: Row) -> None:
    adjusted = prices["adjusted"]
    n = len(adjusted)
    raw = chart["bars"][-n:]
    sources = chart["attribution"][-n:]
    _require(prices["policy"] == PRICE_POLICY and not prices["provisional"])
    _require(0 < n == prices["coverage"] == len(raw) == len(sources))
    _require(len(chart["bars"]) == len(chart["attribution"]))
    days = [row[0] for row in adjusted]
    _require(days == sorted(set(days)) and days[-1] == prices["asOf"])
    _require(set(days) == set(prices["factors"]) and not set(days).intersection(chart["skipped"]))
    actions = {event["day"]: event for event in prices["actions"]}
    _require(len(actions) == len(prices["actions"]) and set(actions) <= set(days[1:]))

    # At the anchor the raw and research prices coincide. A change in scale going
    # backwards is permissible only at a declared, independently priced ex-date.
    scale = 1.0
    anchor = _positive(prices["anchor"])
    for index in reversed(range(n)):
        stamp = days[index]
        _require(raw[index][0] == stamp and len(raw[index]) == len(adjusted[index]) == 5)
        _require(sorted(sources[index].split("+")) == ["sina_day", "tencent_day"])
        _same(prices["factors"][stamp], scale)
        for v, expected in zip(adjusted[index][1:], raw[index][1:], strict=True):
            _same(v, _positive(expected) * scale)
        action = actions.get(stamp)
        if action is not None:
            _require(action["prior"] == days[index - 1])
            _same(action["after"], scale)
            _same(action["factor"], scale * anchor)
            close = _positive(raw[index - 1][-1])
            _same(action["rawClose"], close)
            before = _positive(action["before"])
            reference = _positive(action["reference"])
            _require(
                isclose(reference, close * before / scale, abs_tol=PRICE_POLICY["precisionCny"])
            )
            scale = before


def verify(chart: Row, prices: Row) -> None:
    """Only assess an otherwise available technical signal. Never repair inputs here."""
    try:
        _audit(chart, prices)
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, IndexError) as error:
        raise ValueError(ERROR) from error
