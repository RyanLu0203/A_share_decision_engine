from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pydantic
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.market_data import (
    DAILY_BAR_V1_AMOUNT_CNY_ROUNDING_TOLERANCE,
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
    validate_adjustment_factors,
    validate_daily_bars,
    validate_daily_indicators,
    validate_suspensions,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)


def pit(
    trade_date: date = TRADE_DATE,
    *,
    provider: str = "fixture",
    available: bool = True,
    event_date: date | None = None,
    event_time_of_day: time = time(15),
) -> PITMetadata:
    event_time = datetime.combine(
        event_date or trade_date,
        event_time_of_day,
        tzinfo=SHANGHAI,
    )
    observed_at = event_time.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event_time,
        available_at=(observed_at - timedelta(minutes=1)) if available else None,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        ingestion_run_id=f"run-{provider}",
    )


def bar(**updates: Any) -> DailyBarRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "exchange": Exchange.SSE,
        "trade_date": TRADE_DATE,
        "open": Decimal("10.00"),
        "high": Decimal("10.80"),
        "low": Decimal("9.90"),
        "close": Decimal("10.50"),
        "pre_close": Decimal("9.95"),
        "volume_shares": 1_000_000,
        "amount_cny": Decimal("10400000.25"),
        "pit": pit(),
    }
    values.update(updates)
    return DailyBarRecord(**values)


def test_daily_bar_is_strict_frozen_unadjusted_and_has_explicit_key() -> None:
    record = bar()

    assert record.price_adjustment == "unadjusted"
    assert record.primary_key == ("600000.SH", TRADE_DATE, "fixture")
    assert record.open == Decimal("10.00")
    with pytest.raises(pydantic.ValidationError, match="Instance is frozen"):
        record.close = Decimal("10.60")
    with pytest.raises(pydantic.ValidationError, match="Extra inputs are not permitted"):
        bar(adjusted_close=Decimal("10.50"))


def test_daily_bar_v1_amount_tolerance_is_explicit_and_zero_trade_is_valid() -> None:
    record = bar(volume_shares=0, amount_cny=Decimal("0"))

    assert Decimal("10") == DAILY_BAR_V1_AMOUNT_CNY_ROUNDING_TOLERANCE
    assert record.volume_shares == 0
    assert record.amount_cny == Decimal("0")


@pytest.mark.parametrize(
    "volume_shares, amount_cny",
    [
        (0, Decimal("0.01")),
        (1, Decimal("0")),
    ],
)
def test_daily_bar_volume_and_amount_must_be_zero_together(
    volume_shares: int,
    amount_cny: Decimal,
) -> None:
    with pytest.raises(pydantic.ValidationError, match="either both be zero"):
        bar(volume_shares=volume_shares, amount_cny=amount_cny)


@pytest.mark.parametrize("amount_cny", [Decimal("980"), Decimal("1090")])
def test_daily_bar_accepts_amount_at_price_bounds_with_v1_tolerance(
    amount_cny: Decimal,
) -> None:
    record = bar(volume_shares=100, amount_cny=amount_cny)

    assert record.amount_cny == amount_cny


@pytest.mark.parametrize("amount_cny", [Decimal("979.99"), Decimal("1090.01")])
def test_daily_bar_rejects_amount_outside_price_bounds_and_v1_tolerance(
    amount_cny: Decimal,
) -> None:
    with pytest.raises(pydantic.ValidationError, match="price-times-shares bounds"):
        bar(volume_shares=100, amount_cny=amount_cny)


@pytest.mark.parametrize(
    "volume_shares, amount_cny",
    [
        (1_000_000, Decimal("10400.25")),  # amount left in thousands of CNY
        (10_000, Decimal("10400000.25")),  # volume left in 100-share lots
    ],
)
def test_daily_bar_rejects_provider_unit_scale_mismatches(
    volume_shares: int,
    amount_cny: Decimal,
) -> None:
    with pytest.raises(pydantic.ValidationError, match="price-times-shares bounds"):
        bar(volume_shares=volume_shares, amount_cny=amount_cny)


@pytest.mark.parametrize(
    "updates",
    [
        {"low": Decimal("10.81")},
        {"open": Decimal("10.81")},
        {"close": Decimal("9.89")},
        {"open": Decimal("0")},
        {"pre_close": Decimal("0")},
        {"volume_shares": -1},
        {"amount_cny": Decimal("-0.01")},
    ],
)
def test_daily_bar_rejects_invalid_ohlcv(updates: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        bar(**updates)


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("open", True),
        ("open", 10),
        ("open", 10.0),
        ("open", "10.0"),
        ("open", Decimal("NaN")),
        ("open", Decimal("Infinity")),
        ("amount_cny", False),
        ("amount_cny", Decimal("-Infinity")),
        ("amount_cny", 10_400_000),
        ("volume_shares", True),
        ("volume_shares", Decimal("1000000")),
        ("volume_shares", 1.5),
    ],
)
def test_market_numbers_do_not_coerce_bool_or_non_finite_values(
    field_name: str,
    value: object,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        bar(**{field_name: value})


@pytest.mark.parametrize(
    "updates",
    [
        {"symbol": "600000.SZ"},
        {"symbol": "600000.sh"},
        {"exchange": "SSE"},
        {"trade_date": "2026-09-01"},
        {"pit": pit(event_date=date(2026, 8, 31))},
    ],
)
def test_common_market_identity_and_event_date_are_strict(
    updates: dict[str, Any],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        bar(**updates)


def test_event_date_uses_shanghai_calendar_not_utc_calendar() -> None:
    record = bar()

    assert record.pit.event_time == datetime(2026, 9, 1, 7, tzinfo=UTC)
    assert record.trade_date == TRADE_DATE


def test_daily_bar_rejects_pre_close_event_or_availability_leakage() -> None:
    pre_close_event = datetime.combine(TRADE_DATE, time(9, 30), tzinfo=SHANGHAI)
    with pytest.raises(pydantic.ValidationError, match="exactly 15:00"):
        bar(
            pit=PITMetadata(
                event_time=pre_close_event,
                available_at=pre_close_event + timedelta(minutes=1),
                observed_at=pre_close_event + timedelta(minutes=2),
                ingested_at=pre_close_event + timedelta(minutes=3),
                provider="fixture",
                ingestion_run_id="run-pre-close-event",
            )
        )

    close_event = datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI)
    with pytest.raises(pydantic.ValidationError, match="cannot precede"):
        bar(
            pit=PITMetadata(
                event_time=close_event,
                available_at=close_event - timedelta(minutes=1),
                observed_at=close_event + timedelta(minutes=2),
                ingested_at=close_event + timedelta(minutes=3),
                provider="fixture",
                ingestion_run_id="run-pre-close-availability",
            )
        )


@pytest.mark.parametrize(
    "value",
    [Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity"), True, 1],
)
def test_adjustment_factor_must_be_explicit_finite_positive_decimal(
    value: object,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        AdjustmentFactorRecord(
            symbol="000001.SZ",
            exchange=Exchange.SZSE,
            trade_date=TRADE_DATE,
            adjustment_factor=value,
            pit=pit(event_time_of_day=time()),
        )


def test_adjustment_factor_valid_record_and_key() -> None:
    record = AdjustmentFactorRecord(
        symbol="000001.SZ",
        exchange=Exchange.SZSE,
        trade_date=TRADE_DATE,
        adjustment_factor=Decimal("12.3456"),
        pit=pit(provider="primary", event_time_of_day=time()),
    )

    assert record.primary_key == ("000001.SZ", TRADE_DATE, "primary")


def test_adjustment_factor_requires_midnight_effective_time_without_leakage() -> None:
    with pytest.raises(pydantic.ValidationError, match="exactly 00:00"):
        AdjustmentFactorRecord(
            symbol="000001.SZ",
            exchange=Exchange.SZSE,
            trade_date=TRADE_DATE,
            adjustment_factor=Decimal("1"),
            pit=pit(),
        )

    effective_time = datetime.combine(TRADE_DATE, time(), tzinfo=SHANGHAI)
    with pytest.raises(pydantic.ValidationError, match="cannot precede"):
        AdjustmentFactorRecord(
            symbol="000001.SZ",
            exchange=Exchange.SZSE,
            trade_date=TRADE_DATE,
            adjustment_factor=Decimal("1"),
            pit=PITMetadata(
                event_time=effective_time,
                available_at=effective_time - timedelta(minutes=1),
                observed_at=effective_time + timedelta(minutes=1),
                ingested_at=effective_time + timedelta(minutes=2),
                provider="fixture",
                ingestion_run_id="run-factor-leak",
            ),
        )


def test_daily_indicator_allows_nulls_and_finite_negative_valuation() -> None:
    empty_metrics = DailyIndicatorRecord(
        symbol="920000.BJ",
        exchange=Exchange.BSE,
        trade_date=TRADE_DATE,
        pit=pit(),
    )
    populated = DailyIndicatorRecord(
        symbol="920000.BJ",
        exchange=Exchange.BSE,
        trade_date=TRADE_DATE,
        turnover_rate_pct=Decimal("1.25"),
        free_float_turnover_rate_pct=Decimal("2.50"),
        volume_ratio=Decimal("0.8"),
        total_market_cap_cny=Decimal("1000000000"),
        circulating_market_cap_cny=Decimal("600000000"),
        total_shares=100_000_000,
        circulating_shares=80_000_000,
        free_float_shares=60_000_000,
        pe_ttm=Decimal("-12.5"),
        pb=Decimal("1.2"),
        ps_ttm=Decimal("2.1"),
        dividend_yield_ttm_pct=Decimal("0"),
        pit=pit(),
    )

    assert empty_metrics.turnover_rate_pct is None
    assert populated.pe_ttm == Decimal("-12.5")
    assert populated.primary_key == ("920000.BJ", TRADE_DATE, "fixture")


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("turnover_rate_pct", Decimal("-0.01")),
        ("total_market_cap_cny", Decimal("-1")),
        ("circulating_market_cap_cny", Decimal("NaN")),
        ("total_shares", -1),
        ("circulating_shares", True),
        ("free_float_shares", True),
        ("pe_ttm", Decimal("Infinity")),
        ("pb", False),
        ("ps_ttm", 1.2),
        ("dividend_yield_ttm_pct", Decimal("-0.01")),
    ],
)
def test_daily_indicator_rejects_invalid_metric_values(
    field_name: str,
    value: object,
) -> None:
    with pytest.raises(pydantic.ValidationError):
        DailyIndicatorRecord(
            symbol="920000.BJ",
            exchange=Exchange.BSE,
            trade_date=TRADE_DATE,
            pit=pit(),
            **{field_name: value},
        )


@pytest.mark.parametrize(
    "metrics",
    [
        {"total_shares": 100, "circulating_shares": 101},
        {"circulating_shares": 100, "free_float_shares": 101},
        {"total_shares": 100, "free_float_shares": 101},
        {
            "total_market_cap_cny": Decimal("100"),
            "circulating_market_cap_cny": Decimal("100.01"),
        },
    ],
)
def test_daily_indicator_float_components_cannot_exceed_totals(
    metrics: dict[str, object],
) -> None:
    with pytest.raises(pydantic.ValidationError, match="cannot exceed"):
        DailyIndicatorRecord(
            symbol="920000.BJ",
            exchange=Exchange.BSE,
            trade_date=TRADE_DATE,
            pit=pit(),
            **metrics,
        )


def test_daily_indicator_requires_eod_event_and_nonleaking_availability() -> None:
    with pytest.raises(pydantic.ValidationError, match="exactly 15:00"):
        DailyIndicatorRecord(
            symbol="600000.SH",
            exchange=Exchange.SSE,
            trade_date=TRADE_DATE,
            pit=pit(event_time_of_day=time()),
        )

    close_event = datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI)
    with pytest.raises(pydantic.ValidationError, match="cannot precede"):
        DailyIndicatorRecord(
            symbol="600000.SH",
            exchange=Exchange.SSE,
            trade_date=TRADE_DATE,
            pit=PITMetadata(
                event_time=close_event,
                available_at=close_event - timedelta(minutes=1),
                observed_at=close_event + timedelta(minutes=1),
                ingested_at=close_event + timedelta(minutes=2),
                provider="fixture",
                ingestion_run_id="run-indicator-leak",
            ),
        )


def test_daily_indicator_key_preserves_provider_comparison_rows() -> None:
    primary = DailyIndicatorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        total_market_cap_cny=Decimal("100"),
        pit=pit(provider="primary"),
    )
    fallback = DailyIndicatorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        total_market_cap_cny=Decimal("101"),
        pit=pit(provider="fallback"),
    )

    report = validate_daily_indicators((fallback, primary))

    assert primary.primary_key == ("600000.SH", TRADE_DATE, "primary")
    assert fallback.primary_key == ("600000.SH", TRADE_DATE, "fallback")
    assert report.status is QualityStatus.GREEN


def test_suspension_record_is_strict_and_normalizes_reason() -> None:
    record = SuspensionRecord(
        symbol="000001.SZ",
        exchange=Exchange.SZSE,
        trade_date=TRADE_DATE,
        state=SuspensionState.FULL_DAY_SUSPENSION,
        suspension_reason=" 重大事项 ",
        pit=pit(provider="exchange", event_time_of_day=time()),
    )

    assert record.schema_version == "suspension.v2"
    assert record.suspension_reason == "重大事项"
    assert record.is_suspended is True
    assert record.explains_missing_daily_bar is True
    assert record.primary_key == (
        "000001.SZ",
        TRADE_DATE,
        "exchange",
        SuspensionState.FULL_DAY_SUSPENSION.value,
    )
    with pytest.raises(pydantic.ValidationError):
        SuspensionRecord(
            symbol="000001.SZ",
            exchange=Exchange.SZSE,
            trade_date=TRADE_DATE,
            state=1,  # type: ignore[arg-type]
            pit=pit(event_time_of_day=time()),
        )
    with pytest.raises(pydantic.ValidationError, match="must not be blank"):
        SuspensionRecord(
            symbol="000001.SZ",
            exchange=Exchange.SZSE,
            trade_date=TRADE_DATE,
            state=SuspensionState.FULL_DAY_SUSPENSION,
            suspension_reason="  ",
            pit=pit(event_time_of_day=time()),
        )


def test_suspension_states_require_exact_window_and_effective_time() -> None:
    window = IntradaySuspensionWindow(
        start_time=time(9, 30),
        end_time=time(10),
    )
    intraday = SuspensionRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        state=SuspensionState.INTRADAY_SUSPENSION,
        intraday_window=window,
        pit=pit(event_time_of_day=time(9, 30)),
    )
    resumption = SuspensionRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        state=SuspensionState.RESUMPTION,
        pit=pit(event_time_of_day=time()),
    )

    assert intraday.is_suspended is True
    assert intraday.explains_missing_daily_bar is False
    assert resumption.is_suspended is False
    assert resumption.explains_missing_daily_bar is False

    with pytest.raises(pydantic.ValidationError, match="requires one explicit"):
        SuspensionRecord(
            symbol="600000.SH",
            exchange=Exchange.SSE,
            trade_date=TRADE_DATE,
            state=SuspensionState.INTRADAY_SUSPENSION,
            pit=pit(event_time_of_day=time(9, 30)),
        )
    with pytest.raises(pydantic.ValidationError, match="only intraday"):
        SuspensionRecord(
            symbol="600000.SH",
            exchange=Exchange.SSE,
            trade_date=TRADE_DATE,
            state=SuspensionState.RESUMPTION,
            intraday_window=window,
            pit=pit(event_time_of_day=time()),
        )
    with pytest.raises(pydantic.ValidationError, match="canonical state"):
        SuspensionRecord(
            symbol="600000.SH",
            exchange=Exchange.SSE,
            trade_date=TRADE_DATE,
            state=SuspensionState.FULL_DAY_SUSPENSION,
            pit=pit(),
        )


@pytest.mark.parametrize(
    "updates",
    [
        {"start_time": time(10), "end_time": time(10)},
        {"start_time": time(10, 1), "end_time": time(10)},
        {"start_time": time(9, 30, 1), "end_time": time(10)},
        {
            "start_time": time(9, 30, tzinfo=UTC),
            "end_time": time(10),
        },
    ],
)
def test_intraday_suspension_window_is_strict(updates: dict[str, time]) -> None:
    with pytest.raises(pydantic.ValidationError):
        IntradaySuspensionWindow(**updates)


def test_each_market_dataset_quality_gate_is_green_for_valid_rows() -> None:
    factor = AdjustmentFactorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        adjustment_factor=Decimal("1.5"),
        pit=pit(event_time_of_day=time()),
    )
    indicator = DailyIndicatorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        total_market_cap_cny=Decimal("1"),
        pit=pit(),
    )
    suspension = SuspensionRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        state=SuspensionState.RESUMPTION,
        pit=pit(event_time_of_day=time()),
    )

    reports = (
        validate_daily_bars((bar(),)),
        validate_adjustment_factors((factor,)),
        validate_daily_indicators((indicator,)),
        validate_suspensions((suspension,)),
    )

    assert tuple(report.dataset for report in reports) == (
        DatasetName.DAILY_BAR,
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.SUSPENSION,
    )
    assert all(report.status is QualityStatus.GREEN for report in reports)


def test_quality_gate_reports_duplicate_keys_and_missing_availability() -> None:
    unavailable = bar(pit=pit(available=False))

    report = validate_daily_bars((unavailable, unavailable))

    assert report.status is QualityStatus.RED
    assert report.row_count == 2
    assert tuple(issue.code for issue in report.issues) == (
        "DUPLICATE_PRIMARY_KEY",
        "MISSING_AVAILABLE_AT",
        "MISSING_AVAILABLE_AT",
    )
    assert report.issues[0].record_key == (
        "600000.SH",
        TRADE_DATE.isoformat(),
        "fixture",
    )


def test_market_quality_issue_order_is_independent_of_record_order() -> None:
    shanghai = bar(pit=pit(available=False))
    shenzhen = bar(
        symbol="000001.SZ",
        exchange=Exchange.SZSE,
        pit=pit(available=False),
    )

    forward = validate_daily_bars((shanghai, shenzhen))
    reverse = validate_daily_bars((shenzhen, shanghai))

    assert forward.issues == reverse.issues
    assert tuple(issue.record_key[0] for issue in forward.issues) == (
        "000001.SZ",
        "600000.SH",
    )


@pytest.mark.parametrize(
    "validator, dataset",
    [
        (validate_daily_bars, DatasetName.DAILY_BAR),
        (validate_adjustment_factors, DatasetName.ADJUSTMENT_FACTOR),
        (validate_daily_indicators, DatasetName.DAILY_INDICATOR),
    ],
)
def test_empty_market_dataset_is_a_hard_quality_failure(
    validator: Any,
    dataset: DatasetName,
) -> None:
    report = validator(())

    assert report.dataset is dataset
    assert report.status is QualityStatus.RED
    assert report.issues[0].code == "EMPTY_DATASET"


def test_empty_suspension_dataset_is_a_valid_no_event_observation() -> None:
    report = validate_suspensions(())

    assert report.dataset is DatasetName.SUSPENSION
    assert report.row_count == 0
    assert report.status is QualityStatus.GREEN
    assert report.issues == ()
