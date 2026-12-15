"""Bounded public FY observations for research. Never backdate an observed statement."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ashare_decision_engine.data.providers import annual_statements, industry_snapshot
from ashare_decision_engine.features.fiscal import anchor
from ashare_decision_engine.orchestration.quote_race import SOURCE_ERRORS, QuoteAttempt, race_quotes
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.research_warehouse import (
    ResearchUnavailable,
    verified_review_at,
)

ENDPOINTS = {**annual_statements.ENDPOINTS, **industry_snapshot.ENDPOINTS}
_TIMEOUT = 150
INDUSTRY = "baostock_industry"
type Parsed = dict[str, dict[str, str | None]]
type Progress = Callable[[dict[str, Any]], None]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class Source(_Frozen):
    provider: str
    endpoint: str
    table: str
    started_at: AwareDatetime
    observed_at: AwareDatetime
    elapsed_ms: int = Field(ge=0)
    error: str | None
    values: dict[str, str]


class Review(_Frozen):
    policy: Literal["public-annual.v1", "public-annual.before-deadline.v1"] = "public-annual.v1"
    market_receipt: str
    trade_date: date
    period_end: date
    started_at: AwareDatetime
    available_at: AwareDatetime
    attempts: tuple[Source, ...]
    policy_use_authorized: Literal[False] = False
    historical_signal_authorized: Literal[False] = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        require_sha256(self.market_receipt, field_name="market receipt")
        check_period(
            self.trade_date,
            self.period_end,
            early=self.policy == "public-annual.before-deadline.v1",
        )
        if {a.provider for a in self.attempts} != set(ENDPOINTS) or len(self.attempts) != len(
            ENDPOINTS
        ):
            raise ValueError("one observation for every scheduled source required")
        for a in self.attempts:
            if (
                a.endpoint != ENDPOINTS[a.provider]
                or a.table != _table(a.provider)
                or not self.started_at <= a.started_at <= a.observed_at <= self.available_at
                or (a.error is not None and a.error not in SOURCE_ERRORS)
                or bool(a.values) != (a.error is None)
            ):
                raise ValueError("inconsistent annual evidence")
        return self

    def parse(self) -> dict[str, Parsed]:
        return {
            a.provider: _parse(a.provider, self.trade_date, self.period_end, a.values)
            for a in self.attempts
            if a.error is None
        }


def check_period(day: date, period: date, *, early: bool = False) -> None:
    if period != anchor(day, before_filing_deadline=early):
        raise ValueError("wrong fiscal year for this annual policy")


def _table(provider: str) -> str:
    return "query_stock_industry" if provider == INDUSTRY else annual_statements.REPORTS[provider]


def _parse(provider: str, day: date, period: date, values: dict[str, str]) -> Parsed:
    if provider == INDUSTRY:
        return industry_snapshot.parse_industry(provider, day, values)
    return annual_statements.parse_annual(provider, period, values)


def _fetch(provider: str, period: str, day: date) -> dict[str, str]:
    if provider == INDUSTRY:
        return industry_snapshot.fetch_industry(provider, "", day)
    return annual_statements.fetch_annual(provider, "", date.fromisoformat(period))


def _observe(attempt: QuoteAttempt, day: date, period: date, progress: Progress) -> Source:
    p = attempt.provider
    error = attempt.error
    values = attempt.values
    if not error:
        try:
            parsed = _parse(p, day, period, values)
            key = "code" if p == INDUSTRY else "amount"
            symbol = next((s for s in sorted(parsed) if parsed[s][key] is not None), None)
        except (ValueError, TypeError, KeyError, OverflowError, ArithmeticError):
            error = "INVALID_VALUES"
        else:
            if symbol is not None:
                progress(
                    {
                        "stage": "PROVISIONAL",
                        "provider": p,
                        "table": _table(p),
                        "observed_at": attempt.observed_at.isoformat(),
                        "rows": len(parsed),
                        "sample_symbol": symbol,
                        "sample": parsed[symbol],
                        "policy_use_authorized": False,
                    }
                )
    if error:
        progress({"stage": "SOURCE_FAILED", "provider": p, "error": error})
    return Source(
        provider=p,
        endpoint=ENDPOINTS[p],
        table=_table(p),
        started_at=attempt.started_at,
        observed_at=attempt.observed_at,
        elapsed_ms=attempt.elapsed_ms,
        error=error,
        values={} if error else values,
    )


def collect(
    layout: LakeLayout,
    *,
    scope: str | None,
    receipt: str | None,
    year: int,
    progress: Progress,
    early: bool = False,
) -> Review:
    """Pin one already visible monthly version BEFORE launching the six read-only jobs."""
    start = datetime.now(UTC)
    entry, tables = verified_review_at(
        layout, as_of=start, receipt=receipt, kind="month" if scope else None, scope=scope
    )
    if entry.kind != "month" or not tables["monthly_values"].num_rows:
        raise ResearchUnavailable("A verified, nonempty monthly trading list is required.")
    day = tables["monthly_values"]["trade_date"][0].as_py()
    period = date(year, 12, 31)
    check_period(day, period, early=early)
    progress(
        {
            "stage": "PLAN",
            "trade_date": day.isoformat(),
            "period_end": period.isoformat(),
            "started_at": start.isoformat(),
            "market_receipt": entry.receipt_sha256,
            "endpoints": ENDPOINTS,
            "tables": annual_statements.REPORTS,
            "timeout_seconds": _TIMEOUT,
        }
    )
    attempts = tuple(
        _observe(a, day, period, progress)
        for a in race_quotes(
            tuple(ENDPOINTS), period.isoformat(), day, timeout_seconds=_TIMEOUT, fetch=_fetch
        )
    )
    return Review(
        policy="public-annual.before-deadline.v1" if early else "public-annual.v1",
        market_receipt=entry.receipt_sha256,
        trade_date=day,
        period_end=period,
        started_at=start,
        available_at=datetime.now(UTC),
        attempts=attempts,
    )


def retry_industry(review: Review, progress: Progress) -> Review:
    """Repeat just a failed membership lookup. The caller archives both receipts."""
    old = next(a for a in review.attempts if a.provider == INDUSTRY)
    if not old.error:
        return review
    day = review.trade_date
    end = review.period_end
    progress(dict(stage="RETRY", provider=INDUSTRY, trade_date=day.isoformat(), prior=old.error))
    (a,) = race_quotes((INDUSTRY,), end.isoformat(), day, timeout_seconds=_TIMEOUT, fetch=_fetch)
    source = _observe(a, day, end, progress)
    return Review(
        policy=review.policy,
        market_receipt=review.market_receipt,
        trade_date=day,
        period_end=end,
        started_at=review.started_at,
        available_at=datetime.now(UTC),
        attempts=tuple(source if v.provider == INDUSTRY else v for v in review.attempts),
    )
