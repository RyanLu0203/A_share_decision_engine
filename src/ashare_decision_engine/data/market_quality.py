"""Cross-sectional completeness gates for one primary-provider daily-bar batch."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import date

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    UniverseCoverageStatus,
)
from ashare_decision_engine.data.market_data import DailyBarRecord, SuspensionRecord
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

_PROVIDER_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def validate_daily_market_completeness(
    *,
    expected_universe: ExpectedUniverseSnapshot,
    bars: Sequence[DailyBarRecord],
    suspensions: Sequence[SuspensionRecord],
    primary_provider: str,
) -> QualityReport:
    """Validate one primary-provider bar batch against an attested universe.

    Every expected, non-suspended symbol must have exactly one primary-provider
    bar with known availability. A missing bar is explained only by one same-date,
    same-provider full-day suspension with known availability. Intraday
    suspensions and resumptions never explain a missing daily bar. ST status is
    intentionally irrelevant here: risk-warning securities remain in the legal
    expected universe and require the same coverage evidence.

    The manifest-attested snapshot supplies the exact decision timestamp. Bars
    and suspension evidence must therefore be available by that timestamp; a
    merely non-null but later ``available_at`` cannot satisfy coverage.

    The expected universe must have been rebuilt from exact manifest-pinned
    security-master and calendar versions. Current calendar support is explicit:
    scoped/degraded coverage produces a stable warning and is never mislabeled as
    full A-share coverage. Fallback-provider substitution and market-rule
    interpretation are outside this gate.
    """

    _validate_arguments(primary_provider=primary_provider)
    if not isinstance(expected_universe, ExpectedUniverseSnapshot):
        raise TypeError("expected_universe must be an ExpectedUniverseSnapshot")
    expected_universe.require_manifest_attestation()
    trade_date = expected_universe.trade_date
    issues = list(_coverage_issues(expected_universe))
    expected_by_symbol = {record.symbol: record for record in expected_universe.records}
    expected_symbols = set(expected_by_symbol)

    bar_run_ids = tuple(sorted({bar.pit.ingestion_run_id for bar in bars}))
    if len(bar_run_ids) > 1:
        issues.append(
            _issue(
                "MIXED_DAILY_BAR_INGESTION_RUNS",
                "daily bars from multiple ingestion runs cannot form one completeness batch",
                *bar_run_ids,
            )
        )
    suspension_run_ids = tuple(
        sorted({suspension.pit.ingestion_run_id for suspension in suspensions})
    )
    if len(suspension_run_ids) > 1:
        issues.append(
            _issue(
                "MIXED_SUSPENSION_INGESTION_RUNS",
                "suspensions from multiple ingestion runs cannot form one completeness batch",
                *suspension_run_ids,
            )
        )

    bars_by_symbol: dict[str, list[DailyBarRecord]] = defaultdict(list)
    for bar in sorted(bars, key=_bar_sort_key):
        valid_scope = True
        key = _market_record_key(bar.symbol, bar.trade_date, bar.pit.provider)
        if bar.trade_date != trade_date:
            valid_scope = False
            issues.append(
                _issue(
                    "BAR_DATE_MISMATCH",
                    f"daily bar is outside requested trade date {trade_date.isoformat()}",
                    *key,
                )
            )
        if bar.pit.provider != primary_provider:
            valid_scope = False
            issues.append(
                _issue(
                    "BAR_PROVIDER_MISMATCH",
                    f"daily bar is not from primary provider {primary_provider}",
                    *key,
                )
            )
        if bar.symbol not in expected_symbols:
            valid_scope = False
            issues.append(
                _issue(
                    "UNEXPECTED_BAR_SYMBOL",
                    "daily bar symbol is absent from the expected legal universe",
                    *key,
                )
            )
        if valid_scope:
            if bar.pit.available_at is None:
                issues.append(
                    _issue(
                        "BAR_MISSING_AVAILABLE_AT",
                        "daily bar has no conservative availability timestamp",
                        *key,
                    )
                )
            elif not bar.pit.is_available_by(expected_universe.decision_time):
                issues.append(
                    _issue(
                        "BAR_UNAVAILABLE_AT_DECISION_TIME",
                        "daily bar became available only after the snapshot decision time",
                        *key,
                    )
                )
            bars_by_symbol[bar.symbol].append(bar)

    suspensions_by_symbol: dict[str, list[SuspensionRecord]] = defaultdict(list)
    for suspension in sorted(suspensions, key=_suspension_sort_key):
        valid_scope = True
        key = _market_record_key(
            suspension.symbol,
            suspension.trade_date,
            suspension.pit.provider,
        )
        if suspension.trade_date != trade_date:
            valid_scope = False
            issues.append(
                _issue(
                    "SUSPENSION_DATE_MISMATCH",
                    f"suspension state is outside requested trade date {trade_date.isoformat()}",
                    *key,
                )
            )
        if suspension.pit.provider != primary_provider:
            valid_scope = False
            issues.append(
                _issue(
                    "SUSPENSION_PROVIDER_MISMATCH",
                    f"suspension state is not from primary provider {primary_provider}",
                    *key,
                )
            )
        if suspension.symbol not in expected_symbols:
            valid_scope = False
            issues.append(
                _issue(
                    "UNEXPECTED_SUSPENSION_SYMBOL",
                    "suspension symbol is absent from the expected legal universe",
                    *key,
                )
            )
        if valid_scope:
            if suspension.pit.available_at is None:
                issues.append(
                    _issue(
                        "SUSPENSION_MISSING_AVAILABLE_AT",
                        "suspension state has no conservative availability timestamp",
                        *key,
                    )
                )
            elif not suspension.pit.is_available_by(expected_universe.decision_time):
                issues.append(
                    _issue(
                        "SUSPENSION_UNAVAILABLE_AT_DECISION_TIME",
                        "suspension state became available only after the snapshot decision time",
                        *key,
                    )
                )
            suspensions_by_symbol[suspension.symbol].append(suspension)

    for symbol in sorted(expected_symbols):
        symbol_bars = bars_by_symbol.get(symbol, [])
        symbol_suspensions = suspensions_by_symbol.get(symbol, [])
        coverage_key = (symbol, trade_date.isoformat(), primary_provider)

        if len(symbol_bars) > 1:
            issues.append(
                _issue(
                    "DUPLICATE_DAILY_BAR",
                    f"expected at most one primary-provider bar, found {len(symbol_bars)}",
                    *coverage_key,
                )
            )

        if len(symbol_suspensions) > 1:
            issues.append(
                _issue(
                    "MULTIPLE_SUSPENSION_RECORDS",
                    f"expected at most one suspension state, found {len(symbol_suspensions)}",
                    *coverage_key,
                )
            )
            if len({record.state for record in symbol_suspensions}) > 1:
                issues.append(
                    _issue(
                        "CONFLICTING_SUSPENSION_STATE",
                        "same-day suspension records disagree on canonical state",
                        *coverage_key,
                    )
                )

        if len(symbol_bars) > 1 or len(symbol_suspensions) > 1:
            continue

        has_one_eligible_bar = len(symbol_bars) == 1 and symbol_bars[0].pit.is_available_by(
            expected_universe.decision_time
        )
        has_one_full_day_suspension = (
            len(symbol_suspensions) == 1 and symbol_suspensions[0].explains_missing_daily_bar
        )
        has_one_explaining_suspension = has_one_full_day_suspension and symbol_suspensions[
            0
        ].pit.is_available_by(expected_universe.decision_time)

        # Availability controls whether a full-day state can explain a missing
        # bar; it does not erase the economic contradiction when a bar exists.
        if has_one_full_day_suspension and symbol_bars:
            issues.append(
                _issue(
                    "SUSPENDED_SYMBOL_HAS_BAR",
                    "full-day suspension state conflicts with a same-day daily bar",
                    *coverage_key,
                )
            )
            continue

        if has_one_explaining_suspension:
            continue

        if not has_one_eligible_bar:
            issues.append(
                _issue(
                    "MISSING_DAILY_BAR",
                    "expected non-suspended symbol lacks exactly one PIT-attributed bar",
                    *coverage_key,
                )
            )

    return QualityReport(
        dataset=DatasetName.DAILY_BAR,
        row_count=len(bars),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )


def _validate_arguments(*, primary_provider: str) -> None:
    if _PROVIDER_NAME.fullmatch(primary_provider) is None:
        raise ValueError("primary_provider must be a canonical lower-case identifier")


def _coverage_issues(snapshot: ExpectedUniverseSnapshot) -> tuple[QualityIssue, ...]:
    if snapshot.coverage_status is UniverseCoverageStatus.FULL_A_SHARE:
        return ()
    if snapshot.coverage_status is UniverseCoverageStatus.SCOPED:
        return (
            _warning(
                "EXPECTED_UNIVERSE_SCOPED_COVERAGE",
                "daily completeness covers only the explicitly requested exchange scope",
                snapshot.trade_date.isoformat(),
                *(exchange.value for exchange in snapshot.covered_exchanges),
            ),
        )
    return tuple(
        _warning(
            "EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE",
            "daily completeness excludes an exchange marked unsupported by the pinned policy",
            snapshot.trade_date.isoformat(),
            exchange.value,
        )
        for exchange in snapshot.unsupported_exchanges
    )


def _market_record_key(symbol: str, trade_date: date, provider: str) -> tuple[str, ...]:
    return (symbol, trade_date.isoformat(), provider)


def _bar_sort_key(record: DailyBarRecord) -> tuple[str, date, str]:
    return (record.symbol, record.trade_date, record.pit.provider)


def _suspension_sort_key(record: SuspensionRecord) -> tuple[str, date, str, str]:
    return (
        record.symbol,
        record.trade_date,
        record.pit.provider,
        record.state.value,
    )


def _issue_sort_key(issue: QualityIssue) -> tuple[str, tuple[str, ...], str]:
    return (issue.code, issue.record_key, issue.message)


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


def _warning(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.WARNING,
        message=message,
        record_key=record_key,
    )


__all__ = ["validate_daily_market_completeness"]
