"""Post-hoc diagnostics for frozen account paths. No selection or policy promotion."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from math import erfc, isclose, isfinite, sqrt
from statistics import median
from typing import Any

from ashare_decision_engine.backtest.joint_metrics import paired

type Row = dict[str, Any]
type PathMetrics = tuple[float, float]


def holm(probabilities: Sequence[float]) -> list[float]:
    """Step down across the entire supplied family, keeping original row order."""
    if not probabilities or not all(0 <= p <= 1 for p in probabilities):
        raise ValueError("require a nonempty family of probabilities")
    adjusted = [1.0] * len(probabilities)
    running = 0.0
    for rank, idx in enumerate(sorted(range(len(probabilities)), key=probabilities.__getitem__)):
        running = max(running, (len(probabilities) - rank) * probabilities[idx])
        adjusted[idx] = min(1.0, running)
    return adjusted


def probability(left: list[float], right: list[float], reference: Row) -> Row:
    """Recalculate the original Bartlett/Newey-West contrast before adjusting for multiplicity."""
    values = paired(left, right)
    if values["nw_se"] is None or any(
        not isclose(values[k], float(reference[k]), rel_tol=1e-10, abs_tol=1e-13) for k in values
    ):
        raise ValueError("different or insufficient monthly contrast")
    # A path with no difference has no estimable t statistic. Retaining it with
    # a conservative placeholder avoids silently shrinking the tested family.
    if left == right:
        return dict(identical=True, p=None, mean=0.0)
    if values["nw_se"] <= 0:
        raise ValueError("undefined standardized nonzero contrast")
    mean = values["mean_difference"]
    return dict(identical=False, p=erfc(abs(mean) / values["nw_se"] / sqrt(2)), mean=mean)


def month_ends(days: list[str], labels: list[str]) -> list[int]:
    """Return the indices of the starting capital and the last observed close of each month."""
    if not days or days != sorted(set(days)):
        raise ValueError("unordered or missing daily observations")
    months: dict[str, int] = {}
    for n, stamp in enumerate(days, 1):
        if date.fromisoformat(stamp).isoformat() != stamp:
            raise ValueError("invalid daily observation date")
        months[stamp[:7]] = n
    sequence = [int(y) * 12 + int(m) for y, m in (stamp.split("-") for stamp in months)]
    if labels != list(months) or sequence != list(range(sequence[0], sequence[0] + len(sequence))):
        raise ValueError("misaligned or nonconsecutive months")
    return [0, *months.values()]


def period(marks: list[float], first: int, last: int) -> PathMetrics:
    """Measure daily peak-to-trough loss including the close immediately before the period."""
    if not 0 <= first < last < len(marks):
        raise ValueError("empty or invalid comparison period")
    peak = marks[first]
    drawdown = 0.0
    for n in range(first + 1, last + 1):
        peak = max(peak, marks[n])
        drawdown = min(drawdown, marks[n] / peak - 1)
    return (marks[last] / marks[first]) ** (252 / (last - first)) - 1, drawdown


def windows(
    marks: list[float], ends: list[int], monthly: list[float], lengths: tuple[int, ...]
) -> dict[int, list[PathMetrics]]:
    if (
        not monthly
        or len(ends) != len(monthly) + 1
        or ends[0] != 0
        or ends[-1] != len(marks) - 1
        or ends != sorted(set(ends))
        or not lengths
        or not all(0 < k <= len(monthly) for k in lengths)
        or not all(isfinite(x) and x > 0 for x in marks)
        or any(
            not isclose(marks[ends[i + 1]] / marks[ends[i]] - 1, x, abs_tol=1e-12, rel_tol=1e-10)
            for i, x in enumerate(monthly)
        )
    ):
        raise ValueError("daily NAV, month ends and net returns must reconcile")
    return {
        length: [period(marks, ends[i - length], ends[i]) for i in range(length, len(ends))]
        for length in lengths
    }


def compare_windows(left: list[PathMetrics], right: list[PathMetrics]) -> Row:
    if not left or len(left) != len(right):
        raise ValueError("matched windows required")
    delta = [(a - c, b - d) for (a, b), (c, d) in zip(left, right, strict=True)]
    # Strict improvement in both metrics. Overlapping windows are descriptive only.
    return dict(
        count=len(delta),
        higher=sum(x > 0 for x, _ in delta),
        shallower=sum(y > 0 for _, y in delta),
        both=sum(x > 0 and y > 0 for x, y in delta),
        medianAnnual=median(x for x, _ in delta),
        medianRelief=median(y for _, y in delta),
        lastAnnual=delta[-1][0],
        lastRelief=delta[-1][1],
    )
