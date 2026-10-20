from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import EllipsisType
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.market_reconciliation import (
    DAILY_BAR_RECONCILIATION_POLICY_V1,
    DAILY_BAR_RECONCILIATION_POLICY_VERSION_V1,
    DAILY_BAR_RECONCILIATION_PROFILE_V1,
    DailyBarConflictSummary,
    DailyBarReconciliationPolicy,
    DailyBarReconciliationReport,
    DailyBarReconciliationResult,
    DailyBarReconciliationScope,
    canonical_daily_bar_reconciliation_report_bytes,
    daily_bar_reconciliation_report_sha256,
    daily_bar_source_content_sha256,
    reconcile_daily_bars,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)
DECISION_TIME = datetime.combine(TRADE_DATE, time(15, 10), tzinfo=SHANGHAI)
SYMBOLS = ("000001.SZ", "600000.SH")


def _pit(
    *,
    provider: str,
    symbol: str,
    trade_date: date = TRADE_DATE,
    run_id: str | None = None,
    available_at: datetime | EllipsisType | None = ...,
    source_updated_at: datetime | None = None,
) -> PITMetadata:
    event_time = datetime.combine(trade_date, time(15), tzinfo=SHANGHAI).astimezone(UTC)
    observed_at = event_time + timedelta(minutes=2)
    effective_available_at = (
        event_time + timedelta(minutes=1) if available_at is ... else available_at
    )
    assert effective_available_at is None or isinstance(effective_available_at, datetime)
    if isinstance(effective_available_at, datetime) and effective_available_at >= observed_at:
        observed_at = effective_available_at + timedelta(seconds=1)
    return PITMetadata(
        event_time=event_time,
        available_at=effective_available_at,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        source_record_id=f"{provider}/{symbol}/{trade_date.isoformat()}",
        source_updated_at=source_updated_at,
        ingestion_run_id=run_id or f"run-{provider}",
    )


def _bar(
    symbol: str,
    *,
    provider: str,
    trade_date: date = TRADE_DATE,
    run_id: str | None = None,
    available_at: datetime | EllipsisType | None = ...,
    source_updated_at: datetime | None = None,
    **updates: Any,
) -> DailyBarRecord:
    values: dict[str, Any] = {
        "symbol": symbol,
        "exchange": Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE,
        "trade_date": trade_date,
        "open": Decimal("10.00"),
        "high": Decimal("11.00"),
        "low": Decimal("9.00"),
        "close": Decimal("10.00"),
        "pre_close": Decimal("10.00"),
        "volume_shares": 1_000,
        "amount_cny": Decimal("10000.00"),
        "pit": _pit(
            provider=provider,
            symbol=symbol,
            trade_date=trade_date,
            run_id=run_id,
            available_at=available_at,
            source_updated_at=source_updated_at,
        ),
    }
    values.update(updates)
    return DailyBarRecord(**values)


def _primary() -> tuple[DailyBarRecord, ...]:
    return tuple(_bar(symbol, provider="tushare") for symbol in SYMBOLS)


def _secondary(**updates: Any) -> tuple[DailyBarRecord, ...]:
    return tuple(_bar(symbol, provider="baostock", **updates) for symbol in SYMBOLS)


def _scope(
    *,
    trade_date: date = TRADE_DATE,
    decision_time: datetime = DECISION_TIME,
    symbols: tuple[str, ...] = SYMBOLS,
) -> DailyBarReconciliationScope:
    return DailyBarReconciliationScope(
        trade_date=trade_date,
        decision_time=decision_time,
        symbols=symbols,
    )


def _reconcile(
    *,
    primary: tuple[DailyBarRecord, ...] | None = None,
    secondary: tuple[DailyBarRecord, ...] | None = None,
    scope: DailyBarReconciliationScope | None = None,
) -> DailyBarReconciliationResult:
    return reconcile_daily_bars(
        primary_bars=_primary() if primary is None else primary,
        secondary_bars=_secondary() if secondary is None else secondary,
        scope=_scope() if scope is None else scope,
    )


def _report_values(report: DailyBarReconciliationReport) -> dict[str, Any]:
    return report.model_dump(mode="python", exclude_none=False)


def test_exact_match_is_green_primary_only_and_row_order_independent() -> None:
    forward = _reconcile()
    reverse = _reconcile(
        primary=tuple(reversed(_primary())),
        secondary=tuple(reversed(_secondary())),
        scope=_scope(symbols=tuple(reversed(SYMBOLS))),
    )

    assert forward == reverse
    assert forward.accepted_records == _primary()
    assert tuple(record.pit.provider for record in forward.accepted_records) == (
        "tushare",
        "tushare",
    )
    assert forward.report.profile_version == DAILY_BAR_RECONCILIATION_PROFILE_V1
    assert forward.report.policy.format_version == DAILY_BAR_RECONCILIATION_POLICY_VERSION_V1
    assert forward.report.status is QualityStatus.GREEN
    assert forward.report.primary_row_count == 2
    assert forward.report.secondary_row_count == 2
    assert forward.report.matched_row_count == 2
    assert forward.report.missing_secondary_count == 0
    assert forward.report.conflict_count == 0
    assert forward.report.difference_count == 0
    assert forward.report.missing_secondary_keys == ()
    assert forward.report.conflicts == ()
    assert forward.report.primary_content_sha256 != forward.report.secondary_content_sha256
    assert len(daily_bar_reconciliation_report_sha256(forward.report)) == 64


def test_report_canonical_json_is_stable_strict_and_contains_no_raw_differences() -> None:
    secondary = _secondary(
        open=Decimal("10.02"),
        high=Decimal("11.02"),
        low=Decimal("8.98"),
        close=Decimal("10.02"),
        pre_close=Decimal("10.02"),
        volume_shares=1_101,
        amount_cny=Decimal("11000.01"),
    )
    result = _reconcile(secondary=secondary)

    payload = canonical_daily_bar_reconciliation_report_bytes(result.report)
    assert payload == canonical_daily_bar_reconciliation_report_bytes(result.report)
    assert DailyBarReconciliationReport.model_validate_json(payload, strict=True) == result.report
    assert json.loads(payload)["status"] == "red"
    assert b"8.98" not in payload
    assert b"11.02" not in payload
    assert b"11000.01" not in payload
    assert result.report.conflicts[0].fields == (
        "amount_cny",
        "close",
        "high",
        "low",
        "open",
        "pre_close",
        "volume_shares",
    )
    with pytest.raises(pydantic.ValidationError, match="Instance is frozen"):
        result.report.status = QualityStatus.GREEN
    with pytest.raises(pydantic.ValidationError, match="Extra inputs are not permitted"):
        DailyBarReconciliationReport(
            **(_report_values(result.report) | {"raw_difference": "must-not-persist"})
        )


def test_exact_thresholds_are_inclusive_but_larger_differences_are_red() -> None:
    at_threshold = _secondary(
        open=Decimal("10.01"),
        high=Decimal("11.01"),
        low=Decimal("8.99"),
        close=Decimal("10.01"),
        pre_close=Decimal("10.01"),
        volume_shares=1_100,
        amount_cny=Decimal("11000.00"),
    )
    beyond_threshold = _secondary(
        open=Decimal("10.010001"),
        high=Decimal("11.010001"),
        low=Decimal("8.989999"),
        close=Decimal("10.010001"),
        pre_close=Decimal("10.010001"),
        volume_shares=1_101,
        amount_cny=Decimal("11000.01"),
    )

    assert _reconcile(secondary=at_threshold).report.status is QualityStatus.GREEN
    report = _reconcile(secondary=beyond_threshold).report
    assert report.status is QualityStatus.RED
    assert report.matched_row_count == 0
    assert report.difference_count == 2
    assert tuple(item.record_key for item in report.conflicts) == (
        "000001.SZ|2026-09-01",
        "600000.SH|2026-09-01",
    )


def test_missing_secondary_is_amber_without_substitution() -> None:
    secondary = (_bar("600000.SH", provider="baostock"),)

    result = _reconcile(secondary=secondary)

    assert result.report.status is QualityStatus.AMBER
    assert result.report.secondary_row_count == 1
    assert result.report.matched_row_count == 1
    assert result.report.missing_secondary_count == 1
    assert result.report.conflict_count == 0
    assert result.report.difference_count == 1
    assert result.report.missing_secondary_keys == ("000001.SZ|2026-09-01",)
    assert result.accepted_records == _primary()


def test_empty_secondary_is_deterministic_amber_for_the_entire_scope() -> None:
    first = _reconcile(secondary=()).report
    second = _reconcile(secondary=()).report

    assert first == second
    assert first.status is QualityStatus.AMBER
    assert first.secondary_row_count == 0
    assert first.matched_row_count == 0
    assert first.missing_secondary_count == 2
    assert first.conflict_count == 0
    assert first.missing_secondary_keys == (
        "000001.SZ|2026-09-01",
        "600000.SH|2026-09-01",
    )
    assert first.secondary_content_sha256 == daily_bar_source_content_sha256(
        (), provider="baostock"
    )


@pytest.mark.parametrize("role", ["primary", "secondary"])
def test_duplicate_source_keys_fail_closed(role: str) -> None:
    primary = _primary()
    secondary = _secondary()
    if role == "primary":
        primary = (primary[0], primary[0], primary[1])
    else:
        secondary = (secondary[0], secondary[0], secondary[1])

    with pytest.raises(ValueError, match=f"{role} records contain a duplicate symbol"):
        _reconcile(primary=primary, secondary=secondary)


def test_primary_must_exactly_cover_scope_and_secondary_cannot_expand_it() -> None:
    with pytest.raises(ValueError, match="primary records must exactly cover"):
        _reconcile(primary=(_primary()[0],))

    extra = _bar("000002.SZ", provider="baostock")
    with pytest.raises(ValueError, match="secondary record symbol is outside"):
        _reconcile(secondary=(*_secondary(), extra))


@pytest.mark.parametrize(
    "primary_provider, secondary_provider, message",
    [
        ("fixture", "baostock", "primary record provider must be tushare"),
        ("tushare", "fixture", "secondary record provider must be baostock"),
        ("baostock", "tushare", "primary record provider must be tushare"),
    ],
)
def test_provider_substitution_fails_closed(
    primary_provider: str,
    secondary_provider: str,
    message: str,
) -> None:
    primary = tuple(_bar(symbol, provider=primary_provider) for symbol in SYMBOLS)
    secondary = tuple(_bar(symbol, provider=secondary_provider) for symbol in SYMBOLS)

    with pytest.raises(ValueError, match=message):
        _reconcile(primary=primary, secondary=secondary)


@pytest.mark.parametrize("role", ["primary", "secondary"])
def test_wrong_trade_date_fails_closed(role: str) -> None:
    wrong_date = TRADE_DATE - timedelta(days=1)
    wrong = tuple(_bar(symbol, provider=role, trade_date=wrong_date) for symbol in SYMBOLS)
    primary = wrong if role == "primary" else _primary()
    secondary = wrong if role == "secondary" else _secondary()
    provider_fixed = tuple(
        record.model_copy(
            update={
                "pit": record.pit.model_copy(
                    update={"provider": "tushare" if role == "primary" else "baostock"}
                )
            }
        )
        for record in wrong
    )
    if role == "primary":
        primary = provider_fixed
    else:
        secondary = provider_fixed

    with pytest.raises(ValueError, match=f"{role} record trade_date is outside"):
        _reconcile(primary=primary, secondary=secondary)


def test_scope_rejects_bse_duplicates_naive_time_and_preclose_decision() -> None:
    with pytest.raises(pydantic.ValidationError, match="SSE/SZSE"):
        _scope(symbols=("430001.BJ",))
    with pytest.raises(pydantic.ValidationError, match="unique"):
        _scope(symbols=("600000.SH", "600000.SH"))
    with pytest.raises(pydantic.ValidationError, match="timezone-aware"):
        _scope(decision_time=DECISION_TIME.replace(tzinfo=None))
    with pytest.raises(pydantic.ValidationError, match="cannot precede market close"):
        _scope(
            decision_time=datetime.combine(
                TRADE_DATE,
                time(14, 59),
                tzinfo=SHANGHAI,
            )
        )


@pytest.mark.parametrize("role", ["primary", "secondary"])
@pytest.mark.parametrize("availability", [None, "future"])
def test_missing_or_future_availability_fails_closed(role: str, availability: str | None) -> None:
    available_at = (
        None if availability is None else DECISION_TIME.astimezone(UTC) + timedelta(seconds=1)
    )
    provider = "tushare" if role == "primary" else "baostock"
    attacked = tuple(
        _bar(symbol, provider=provider, available_at=available_at) for symbol in SYMBOLS
    )

    with pytest.raises(ValueError, match=r"available_at|unavailable at decision_time"):
        _reconcile(
            primary=attacked if role == "primary" else _primary(),
            secondary=attacked if role == "secondary" else _secondary(),
        )


@pytest.mark.parametrize("role", ["primary", "secondary"])
def test_post_decision_source_revision_fails_closed(role: str) -> None:
    provider = "tushare" if role == "primary" else "baostock"
    attacked = tuple(
        _bar(
            symbol,
            provider=provider,
            source_updated_at=DECISION_TIME.astimezone(UTC) + timedelta(seconds=1),
        )
        for symbol in SYMBOLS
    )

    with pytest.raises(ValueError, match="source revision postdates decision_time"):
        _reconcile(
            primary=attacked if role == "primary" else _primary(),
            secondary=attacked if role == "secondary" else _secondary(),
        )


@pytest.mark.parametrize("role", ["primary", "secondary"])
@pytest.mark.parametrize("future_field", ["observed_at", "ingested_at"])
def test_post_decision_observation_or_ingestion_fails_closed(
    role: str,
    future_field: str,
) -> None:
    provider = "tushare" if role == "primary" else "baostock"
    future = DECISION_TIME.astimezone(UTC) + timedelta(seconds=1)
    attacked_records: list[DailyBarRecord] = []
    for symbol in SYMBOLS:
        record = _bar(symbol, provider=provider)
        pit_updates = {future_field: future}
        if future_field == "observed_at":
            pit_updates["ingested_at"] = future + timedelta(seconds=1)
        attacked_records.append(
            record.model_copy(update={"pit": record.pit.model_copy(update=pit_updates)})
        )

    with pytest.raises(
        ValueError,
        match=f"{future_field.removesuffix('_at')}.*after decision_time",
    ):
        attacked = tuple(attacked_records)
        _reconcile(
            primary=attacked if role == "primary" else _primary(),
            secondary=attacked if role == "secondary" else _secondary(),
        )


@pytest.mark.parametrize("role", ["primary", "secondary"])
def test_mixed_ingestion_runs_fail_closed(role: str) -> None:
    provider = "tushare" if role == "primary" else "baostock"
    attacked = (
        _bar(SYMBOLS[0], provider=provider, run_id="run-a"),
        _bar(SYMBOLS[1], provider=provider, run_id="run-b"),
    )

    with pytest.raises(ValueError, match=f"{role} records cannot mix ingestion runs"):
        _reconcile(
            primary=attacked if role == "primary" else _primary(),
            secondary=attacked if role == "secondary" else _secondary(),
        )


def test_v1_policy_values_are_explicit_fixed_decimals_and_frozen() -> None:
    policy = DAILY_BAR_RECONCILIATION_POLICY_V1

    assert policy.price_absolute_tolerance_cny == Decimal("0.01")
    assert policy.volume_absolute_tolerance_shares == Decimal("100")
    assert policy.amount_absolute_tolerance_cny == Decimal("1000")
    with pytest.raises(pydantic.ValidationError, match="explicit finite Decimal"):
        DailyBarReconciliationPolicy(
            price_absolute_tolerance_cny="0.01",  # type: ignore[arg-type]
        )
    with pytest.raises(pydantic.ValidationError, match="immutable"):
        DailyBarReconciliationPolicy(price_absolute_tolerance_cny=Decimal("0.02"))
    with pytest.raises(pydantic.ValidationError, match="Instance is frozen"):
        policy.price_absolute_tolerance_cny = Decimal("0")


def test_source_content_hash_is_row_order_and_decimal_scale_independent() -> None:
    records = _primary()
    equivalent_scale = (
        records[0].model_copy(update={"open": Decimal("10.0")}),
        records[1],
    )

    expected = daily_bar_source_content_sha256(records, provider="tushare")
    assert daily_bar_source_content_sha256(tuple(reversed(records)), provider="tushare") == expected
    assert daily_bar_source_content_sha256(equivalent_scale, provider="tushare") == expected
    assert daily_bar_source_content_sha256(_secondary(), provider="baostock") != expected
    with pytest.raises(ValueError, match="declared provider"):
        daily_bar_source_content_sha256(records, provider="baostock")


@pytest.mark.parametrize(
    "update, message",
    [
        ({"primary_row_count": 1}, "primary_row_count"),
        ({"secondary_row_count": 1}, "secondary_row_count"),
        ({"matched_row_count": 1}, "matched_row_count"),
        ({"missing_secondary_count": 1}, "missing_secondary_count"),
        ({"conflict_count": 1}, "conflict_count"),
        ({"difference_count": 1}, "difference_count"),
        ({"differences_sha256": "0" * 64}, "differences_sha256"),
        ({"status": QualityStatus.RED}, "status"),
    ],
)
def test_report_rejects_forged_derived_evidence(
    update: dict[str, Any],
    message: str,
) -> None:
    report = _reconcile().report

    with pytest.raises(pydantic.ValidationError, match=message):
        DailyBarReconciliationReport(**(_report_values(report) | update))


def test_report_rejects_out_of_scope_overlap_and_unsorted_differences() -> None:
    missing = _reconcile(secondary=()).report
    values = _report_values(missing)
    with pytest.raises(pydantic.ValidationError, match="canonical order"):
        DailyBarReconciliationReport(
            **(values | {"missing_secondary_keys": tuple(reversed(missing.missing_secondary_keys))})
        )
    with pytest.raises(pydantic.ValidationError, match="declared scope"):
        DailyBarReconciliationReport(
            **(values | {"missing_secondary_keys": ("000002.SZ|2026-09-01",)})
        )

    conflict = DailyBarConflictSummary(
        symbol="000001.SZ",
        trade_date=TRADE_DATE,
        fields=("open",),
    )
    with pytest.raises(pydantic.ValidationError, match="both missing and conflicting"):
        DailyBarReconciliationReport(
            **(
                values
                | {
                    "conflicts": (conflict,),
                    "secondary_row_count": 0,
                    "matched_row_count": 0,
                    "conflict_count": 1,
                    "difference_count": 3,
                    "differences_sha256": "0" * 64,
                    "status": QualityStatus.RED,
                }
            )
        )


def test_result_cannot_claim_secondary_rows_as_accepted() -> None:
    report = _reconcile().report

    with pytest.raises(ValueError, match="Tushare primary"):
        DailyBarReconciliationResult(
            accepted_records=_secondary(),
            report=report,
        )


def test_public_api_rejects_non_sequences_and_wrong_types() -> None:
    with pytest.raises(TypeError, match="finite Sequence"):
        reconcile_daily_bars(
            primary_bars=(record for record in _primary()),  # type: ignore[arg-type]
            secondary_bars=_secondary(),
            scope=_scope(),
        )
    with pytest.raises(TypeError, match="exact DailyBarRecord"):
        reconcile_daily_bars(
            primary_bars=(object(),),  # type: ignore[arg-type]
            secondary_bars=_secondary(),
            scope=_scope(),
        )
    with pytest.raises(TypeError, match="scope"):
        reconcile_daily_bars(
            primary_bars=_primary(),
            secondary_bars=_secondary(),
            scope=object(),  # type: ignore[arg-type]
        )


def test_model_copy_cannot_bypass_the_canonical_daily_bar_boundary() -> None:
    forged = _primary()[0].model_copy(update={"exchange": Exchange.BSE})

    with pytest.raises(ValueError, match="non-canonical DailyBarRecord"):
        _reconcile(primary=(forged, _primary()[1]))
