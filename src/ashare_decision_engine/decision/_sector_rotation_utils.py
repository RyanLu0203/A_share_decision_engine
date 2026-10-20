"""Private deterministic arithmetic and canonicalization helpers."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from ashare_decision_engine.data.quality import QualityStatus

if TYPE_CHECKING:
    from ashare_decision_engine.decision._sector_rotation_contracts import (
        SectorRotationPolicy,
    )

_WARNING: Final = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ONE: Final = Decimal(1)
_ZERO: Final = Decimal(0)
_TWO: Final = Decimal(2)


class SectorRotationError(ValueError):
    """Raised when a sector baseline cannot be reproduced safely."""


def _return_value(row: Mapping[str, object]) -> Decimal:
    return _decimal_row_value(row, "factor_adjusted_close_return")


def _decimal_row_value(row: Mapping[str, object], field_name: str) -> Decimal:
    value = row.get(field_name)
    return _require_finite_decimal(value, field_name=field_name)


def _require_finite_decimal(value: object, *, field_name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise SectorRotationError(f"{field_name} must be a finite Decimal")
    return value


def _aware_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise SectorRotationError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _worst_quality(*values: QualityStatus) -> QualityStatus:
    materialized = tuple(values)
    if any(value not in {QualityStatus.GREEN, QualityStatus.AMBER} for value in materialized):
        raise SectorRotationError("sector inputs must have GREEN or AMBER quality")
    if QualityStatus.AMBER in materialized:
        return QualityStatus.AMBER
    return QualityStatus.GREEN


def _mean(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise SectorRotationError("cannot average an empty series")
    return sum(values, _ZERO) / Decimal(len(values))


def _median(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise SectorRotationError("cannot calculate a median for an empty series")
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / _TWO


def _compound(values: Sequence[Decimal]) -> Decimal:
    wealth = _ONE
    for value in values:
        if value <= -_ONE:
            raise SectorRotationError("daily adjusted return must be greater than -1")
        wealth *= _ONE + value
    return wealth - _ONE


def _terminal_drawdown(values: Sequence[Decimal]) -> Decimal:
    wealth = _ONE
    peak = _ONE
    for value in values:
        wealth *= _ONE + value
        peak = max(peak, wealth)
    if peak <= _ZERO:
        raise SectorRotationError("trend wealth path is invalid")
    return wealth / peak - _ONE


def _population_stddev(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise SectorRotationError("cannot calculate volatility for an empty series")
    mean = _mean(values)
    variance = _mean(tuple((value - mean) ** 2 for value in values))
    return variance.sqrt()


def _symmetric_change(current: Decimal, previous: Decimal) -> Decimal:
    denominator = abs(current) + abs(previous)
    if denominator == _ZERO:
        return _ZERO
    return _clamp((current - previous) / denominator)


def _clamp(value: Decimal) -> Decimal:
    return min(_ONE, max(-_ONE, value))


def _clamp01(value: Decimal) -> Decimal:
    return min(_ONE, max(_ZERO, value))


def _canonical_warning_code(value: str) -> str:
    normalized = value.replace(":", "_").replace("-", "_")
    if _WARNING.fullmatch(normalized) is None:
        raise SectorRotationError("source warning code cannot be represented canonically")
    return normalized


def _quantize(value: Decimal, policy: SectorRotationPolicy) -> Decimal:
    if not value.is_finite():
        raise SectorRotationError("sector calculation produced a non-finite value")
    try:
        with localcontext() as context:
            context.prec = 64
            rounded = value.quantize(policy.numeric_quantum, rounding=ROUND_HALF_EVEN)
    except DecimalException as error:
        raise SectorRotationError(
            "sector value cannot be represented by numeric_quantum"
        ) from error
    return _ZERO.quantize(policy.numeric_quantum) if rounded == _ZERO else rounded


def _content_hash(domain: str, payload: object) -> str:
    encoded = json.dumps(
        _jsonable(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(domain.encode("ascii") + b"\x00" + encoded).hexdigest()


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise SectorRotationError("canonical JSON cannot encode non-finite Decimal")
        return format(value, "f")
    if isinstance(value, datetime):
        return _aware_utc(value, field_name="canonical datetime").isoformat().replace("+00:00", "Z")
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise SectorRotationError(f"unsupported canonical JSON value: {type(value).__name__}")
