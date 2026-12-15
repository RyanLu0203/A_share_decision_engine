"""Bounded concurrent annual observations, pinned to a verified public valuation."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator

from ashare_decision_engine.data.providers.quality_statements import (
    ENDPOINTS,
    REPORTS,
    fetch_quality,
    parse_quality,
)
from ashare_decision_engine.features.fiscal import anchor
from ashare_decision_engine.orchestration import monthly_valuation
from ashare_decision_engine.orchestration.annual_review import (
    Parsed,
    Progress,
    Source,
    check_period,
)
from ashare_decision_engine.orchestration.quote_race import (
    SOURCE_ERRORS,
    QuoteAttempt,
    race_quotes,
)
from ashare_decision_engine.storage._decision_snapshot_io import require_sha256
from ashare_decision_engine.storage.layout import LakeLayout

_TIMEOUT = 150


def schedule(day: date, *, early: bool = False) -> dict[str, tuple[str, date]]:
    fy = anchor(day, before_filing_deadline=early).year
    return {
        f"{provider}@{year}": (provider, date(year, 12, 31))
        for year in range(fy, fy - 3, -1)
        for provider in REPORTS
        if provider != "quality_indicators" or year == fy
    }


class QualityReview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    policy: Literal["public-quality-inputs.v1", "public-quality-inputs.before-deadline.v1"] = (
        "public-quality-inputs.v1"
    )
    valuation_sha256: str
    trade_date: date
    started_at: AwareDatetime
    available_at: AwareDatetime
    attempts: tuple[Source, ...]
    policy_use_authorized: Literal[False] = False
    historical_signal_authorized: Literal[False] = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        require_sha256(self.valuation_sha256, field_name="valuation report")
        jobs = schedule(self.trade_date, early=self.early)
        if len(self.attempts) != len(jobs) or {a.provider for a in self.attempts} != jobs.keys():
            raise ValueError("one observation per annual table and period required")
        for attempt in self.attempts:
            provider, _ = jobs[attempt.provider]
            if (
                attempt.endpoint != ENDPOINTS[provider]
                or attempt.table != REPORTS[provider]
                or not self.started_at
                <= attempt.started_at
                <= attempt.observed_at
                <= self.available_at
                or (attempt.error is not None and attempt.error not in SOURCE_ERRORS)
                or bool(attempt.values) != (attempt.error is None)
            ):
                raise ValueError("inconsistent quality evidence")
        return self

    @property
    def early(self) -> bool:
        return self.policy == "public-quality-inputs.before-deadline.v1"

    def parse(self) -> dict[str, Parsed]:
        jobs = schedule(self.trade_date, early=self.early)
        return {
            a.provider: parse_quality(*jobs[a.provider], a.values)
            for a in self.attempts
            if a.error is None
        }


def verified_valuation(layout: LakeLayout, digest: str) -> dict[str, Any]:
    report = monthly_valuation.replay(layout, digest)
    if report["format"] != "monthly-valuation-observed.v1" or not report["rows"]:
        raise ValueError("a nonempty public valuation is required")
    check_period(
        date.fromisoformat(report["trade_date"]),
        date.fromisoformat(report["public_inputs"]["period_end"]),
        early=report["public_inputs"]["policy"] == "public-annual.before-deadline.v1",
    )
    return report


def _fetch(job: str, symbol: str, day: date) -> dict[str, str]:
    provider, period = schedule(day).get(job) or schedule(day, early=True)[job]
    return fetch_quality(provider, symbol, period)


def _observe(a: QuoteAttempt, day: date, progress: Progress, *, early: bool = False) -> Source:
    provider, period = schedule(day, early=early)[a.provider]
    error = a.error
    metadata = {
        "provider": a.provider,
        "endpoint": ENDPOINTS[provider],
        "table": REPORTS[provider],
    }
    if not error:
        try:
            parsed = parse_quality(provider, period, a.values)
        except (ValueError, TypeError, KeyError, OverflowError, ArithmeticError):
            error = "INVALID_VALUES"
        else:
            symbol = min(parsed)
            progress(
                {
                    "stage": "PROVISIONAL",
                    **metadata,
                    "observed_at": a.observed_at.isoformat(),
                    "rows": len(parsed),
                    "sample_symbol": symbol,
                    "sample": parsed[symbol],
                    "policy_use_authorized": False,
                }
            )
    if error:
        progress({"stage": "SOURCE_FAILED", **metadata, "error": error})
    return Source(
        **metadata,
        started_at=a.started_at,
        observed_at=a.observed_at,
        elapsed_ms=a.elapsed_ms,
        error=error,
        values={} if error else a.values,
    )


def collect(layout: LakeLayout, digest: str, progress: Progress) -> QualityReview:
    report = verified_valuation(layout, digest)
    day = date.fromisoformat(report["trade_date"])
    start = datetime.now(UTC)
    if datetime.fromisoformat(report["as_of"]) > start:
        raise ValueError("valuation not available yet")
    early = report["public_inputs"]["policy"] == "public-annual.before-deadline.v1"
    jobs = tuple(schedule(day, early=early))
    progress(
        {
            "stage": "PLAN",
            "valuation_sha256": digest,
            "trade_date": day.isoformat(),
            "started_at": start.isoformat(),
            "vendor": "Eastmoney",
            "jobs": jobs,
            "endpoints": ENDPOINTS,
            "tables": REPORTS,
            "timeout_seconds": _TIMEOUT,
        }
    )
    attempts = tuple(
        _observe(a, day, progress, early=early)
        for a in race_quotes(jobs, "", day, timeout_seconds=_TIMEOUT, fetch=_fetch)
    )
    return QualityReview(
        policy="public-quality-inputs.before-deadline.v1" if early else "public-quality-inputs.v1",
        valuation_sha256=digest,
        trade_date=day,
        started_at=start,
        available_at=datetime.now(UTC),
        attempts=attempts,
    )
