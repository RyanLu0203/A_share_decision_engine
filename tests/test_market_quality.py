from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    UniverseCoverageStatus,
)
from ashare_decision_engine.data.market_data import (
    DailyBarRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.market_quality import (
    validate_daily_market_completeness,
)
from ashare_decision_engine.data.quality import (
    DataQualityError,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    validate_calendar_coverage,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.reference import (
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import (
    PublishedSilverDataset,
    SilverStorageError,
    SilverWriteContext,
)
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)
PRIMARY = "primary"
DECISION_TIME = datetime.combine(TRADE_DATE, time(15, 10), tzinfo=SHANGHAI)
ALL_EXCHANGES = (Exchange.BSE, Exchange.SSE, Exchange.SZSE)


def pit(
    event_date: date = TRADE_DATE,
    *,
    provider: str = PRIMARY,
    available: bool = True,
    event_time_of_day: time = time(15),
    run_id: str | None = None,
) -> PITMetadata:
    event_time = datetime.combine(event_date, event_time_of_day, tzinfo=SHANGHAI)
    observed_at = event_time.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event_time,
        available_at=(observed_at - timedelta(minutes=1)) if available else None,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        ingestion_run_id=run_id or f"run-{provider}",
    )


def security(
    symbol: str,
    *,
    risk_status: RiskWarningStatus = RiskWarningStatus.NORMAL,
    available: bool = True,
) -> SecurityMasterRecord:
    exchange = (
        Exchange.SSE
        if symbol.endswith(".SH")
        else Exchange.SZSE
        if symbol.endswith(".SZ")
        else Exchange.BSE
    )
    board = Board.BSE if exchange is Exchange.BSE else Board.MAIN
    return SecurityMasterRecord(
        symbol=symbol,
        provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
        exchange=exchange,
        board=board,
        list_date=date(2020, 1, 1),
        effective_name=f"测试{symbol}",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=risk_status,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=pit(date(2020, 1, 1), provider="fixture", available=available),
    )


def bar(
    symbol: str,
    *,
    trade_date: date = TRADE_DATE,
    provider: str = PRIMARY,
    available: bool = True,
    run_id: str | None = None,
) -> DailyBarRecord:
    exchange = (
        Exchange.SSE
        if symbol.endswith(".SH")
        else Exchange.SZSE
        if symbol.endswith(".SZ")
        else Exchange.BSE
    )
    return DailyBarRecord(
        symbol=symbol,
        exchange=exchange,
        trade_date=trade_date,
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("9"),
        close=Decimal("10.5"),
        pre_close=Decimal("9.8"),
        volume_shares=1_000,
        amount_cny=Decimal("10200"),
        pit=pit(trade_date, provider=provider, available=available, run_id=run_id),
    )


def suspension(
    symbol: str,
    state: SuspensionState = SuspensionState.FULL_DAY_SUSPENSION,
    *,
    trade_date: date = TRADE_DATE,
    provider: str = PRIMARY,
    available: bool = True,
    run_id: str | None = None,
) -> SuspensionRecord:
    exchange = (
        Exchange.SSE
        if symbol.endswith(".SH")
        else Exchange.SZSE
        if symbol.endswith(".SZ")
        else Exchange.BSE
    )
    window = (
        IntradaySuspensionWindow(
            start_time=time(9, 30),
            end_time=time(10),
        )
        if state is SuspensionState.INTRADAY_SUSPENSION
        else None
    )
    event_time_of_day = window.start_time if window is not None else time()
    return SuspensionRecord(
        symbol=symbol,
        exchange=exchange,
        trade_date=trade_date,
        state=state,
        intraday_window=window,
        pit=pit(
            trade_date,
            provider=provider,
            available=available,
            event_time_of_day=event_time_of_day,
            run_id=run_id,
        ),
    )


def _layout(root: Path) -> LakeLayout:
    return LakeLayout(
        root=root / "data",
        artifacts_root=root / "artifacts",
        state_db=root / "data/state/state.sqlite3",
    )


def _write_context(provider: str) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(f"run-{provider}",),
        providers=(provider,),
        request_fingerprints=(f"request-{provider}",),
        source_schema_fingerprints=(f"schema-{provider}",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )


def _calendar_records(
    *,
    open_exchanges: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE),
    included_exchanges: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE),
) -> tuple[TradingSessionRecord, ...]:
    records = []
    for exchange in included_exchanges:
        is_open = exchange in set(open_exchanges)
        records.append(
            TradingSessionRecord(
                exchange=exchange,
                session_date=TRADE_DATE,
                is_open=is_open,
                open_time=time(9, 30) if is_open else None,
                close_time=time(15) if is_open else None,
                rule_version="cn-cash-v1",
                pit=pit(TRADE_DATE, provider="calendar"),
            )
        )
    return derive_open_session_links(tuple(records))


def _publish_reference_sources(
    root: Path,
    expected: tuple[SecurityMasterRecord, ...],
    *,
    open_exchanges: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE),
    included_exchanges: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE),
) -> tuple[PublishedSilverDataset, PublishedSilverDataset]:
    layout = _layout(root)
    security_dataset = publish_security_master_history(
        layout=layout,
        records=expected,
        context=_write_context("security"),
    )
    calendar = _calendar_records(
        open_exchanges=open_exchanges,
        included_exchanges=included_exchanges,
    )
    calendar_quality = validate_calendar_coverage(
        calendar,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        exchanges=included_exchanges,
    )
    calendar_dataset = publish_trading_calendar(
        layout=layout,
        records=calendar,
        quality_report=calendar_quality,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        exchanges=included_exchanges,
        context=_write_context("calendar"),
    )
    return security_dataset, calendar_dataset


@cache
def expected_snapshot(
    expected: tuple[SecurityMasterRecord, ...],
    requested_exchanges: tuple[Exchange, ...] = ALL_EXCHANGES,
    open_exchanges: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE),
) -> ExpectedUniverseSnapshot:
    with TemporaryDirectory() as temporary_directory:
        security_dataset, calendar_dataset = _publish_reference_sources(
            Path(temporary_directory),
            expected,
            open_exchanges=open_exchanges,
        )
        return load_expected_universe_snapshot(
            security_master_manifest_path=security_dataset.manifest_path,
            security_master_manifest_sha256=security_dataset.manifest_sha256,
            calendar_manifest_path=calendar_dataset.manifest_path,
            calendar_manifest_sha256=calendar_dataset.manifest_sha256,
            decision_time=DECISION_TIME,
            trade_date=TRADE_DATE,
            exchanges=requested_exchanges,
        )


def validate(
    *,
    expected: tuple[SecurityMasterRecord, ...],
    bars: tuple[DailyBarRecord, ...],
    suspensions: tuple[SuspensionRecord, ...] = (),
) -> QualityReport:
    return validate_daily_market_completeness(
        expected_universe=expected_snapshot(expected),
        bars=bars,
        suspensions=suspensions,
        primary_provider=PRIMARY,
    )


def codes(report: Any) -> tuple[str, ...]:
    return tuple(issue.code for issue in report.issues if issue.severity is QualitySeverity.ERROR)


def test_complete_primary_batch_is_amber_only_for_explicit_bse_gap_and_keeps_st() -> None:
    normal = security("600000.SH")
    st = security("000001.SZ", risk_status=RiskWarningStatus.ST)

    report = validate(
        expected=(st, normal),
        bars=(bar(normal.symbol), bar(st.symbol)),
    )

    assert report.status is QualityStatus.AMBER
    assert report.row_count == 2
    assert codes(report) == ()
    assert tuple(issue.code for issue in report.issues) == (
        "EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE",
    )
    assert report.issues[0].record_key == (TRADE_DATE.isoformat(), Exchange.BSE.value)


def test_one_available_full_day_suspension_explains_missing_bar() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(),
        suspensions=(suspension(expected.symbol),),
    )

    assert report.status is QualityStatus.AMBER


def test_missing_non_suspended_bar_is_red() -> None:
    expected = security("600000.SH")

    report = validate(expected=(expected,), bars=())

    assert report.status is QualityStatus.RED
    assert codes(report) == ("MISSING_DAILY_BAR",)
    error = next(issue for issue in report.issues if issue.severity is QualitySeverity.ERROR)
    assert error.record_key == (
        expected.symbol,
        TRADE_DATE.isoformat(),
        PRIMARY,
    )


def test_duplicate_primary_bar_is_red_and_deterministic() -> None:
    expected = security("600000.SH")
    first = bar(expected.symbol)
    second = bar(expected.symbol)

    report = validate(expected=(expected,), bars=(second, first))

    assert report.status is QualityStatus.RED
    assert codes(report) == ("DUPLICATE_DAILY_BAR",)
    assert all(
        issue.record_key == (expected.symbol, TRADE_DATE.isoformat(), PRIMARY)
        for issue in report.issues
        if issue.severity is QualitySeverity.ERROR
    )


def test_unexpected_bar_and_suspension_symbols_are_red() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(bar(expected.symbol), bar("000001.SZ")),
        suspensions=(suspension("920000.BJ"),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "UNEXPECTED_BAR_SYMBOL",
        "UNEXPECTED_SUSPENSION_SYMBOL",
    )


def test_wrong_date_and_provider_records_do_not_satisfy_coverage() -> None:
    expected = security("600000.SH")
    wrong_date = TRADE_DATE + timedelta(days=1)

    report = validate(
        expected=(expected,),
        bars=(bar(expected.symbol, trade_date=wrong_date),),
        suspensions=(suspension(expected.symbol, provider="fallback"),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "BAR_DATE_MISMATCH",
        "MISSING_DAILY_BAR",
        "SUSPENSION_PROVIDER_MISMATCH",
    )


def test_unavailable_bar_is_red_and_does_not_satisfy_coverage() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(bar(expected.symbol, available=False),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == ("BAR_MISSING_AVAILABLE_AT", "MISSING_DAILY_BAR")


def test_bar_available_only_after_decision_is_red_and_does_not_satisfy_coverage() -> None:
    expected = security("600000.SH")
    late_bar = bar(expected.symbol)
    late_bar = late_bar.model_copy(
        update={
            "pit": late_bar.pit.model_copy(
                update={
                    "available_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=1),
                    "observed_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=2),
                    "ingested_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=3),
                }
            )
        }
    )

    report = validate(expected=(expected,), bars=(late_bar,))

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "BAR_UNAVAILABLE_AT_DECISION_TIME",
        "MISSING_DAILY_BAR",
    )


def test_unavailable_suspension_does_not_explain_missing_bar() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(),
        suspensions=(suspension(expected.symbol, available=False),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "MISSING_DAILY_BAR",
        "SUSPENSION_MISSING_AVAILABLE_AT",
    )


def test_suspension_available_only_after_decision_does_not_explain_missing_bar() -> None:
    expected = security("600000.SH")
    late_suspension = suspension(expected.symbol)
    late_suspension = late_suspension.model_copy(
        update={
            "pit": late_suspension.pit.model_copy(
                update={
                    "available_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=1),
                    "observed_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=2),
                    "ingested_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=3),
                }
            )
        }
    )

    report = validate(expected=(expected,), bars=(), suspensions=(late_suspension,))

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "MISSING_DAILY_BAR",
        "SUSPENSION_UNAVAILABLE_AT_DECISION_TIME",
    )


def test_multiple_and_conflicting_suspensions_are_red() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(),
        suspensions=(
            suspension(expected.symbol),
            suspension(expected.symbol, SuspensionState.RESUMPTION),
        ),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "CONFLICTING_SUSPENSION_STATE",
        "MULTIPLE_SUSPENSION_RECORDS",
    )


def test_available_full_day_suspension_conflicts_with_same_day_bar() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(bar(expected.symbol),),
        suspensions=(suspension(expected.symbol),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == ("SUSPENDED_SYMBOL_HAS_BAR",)


def test_unavailable_full_day_still_conflicts_with_same_day_bar() -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(bar(expected.symbol),),
        suspensions=(suspension(expected.symbol, available=False),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == (
        "SUSPENDED_SYMBOL_HAS_BAR",
        "SUSPENSION_MISSING_AVAILABLE_AT",
    )


@pytest.mark.parametrize(
    "state",
    [
        SuspensionState.INTRADAY_SUSPENSION,
        SuspensionState.RESUMPTION,
    ],
)
def test_intraday_or_resumption_with_bar_is_valid_coverage(
    state: SuspensionState,
) -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(bar(expected.symbol),),
        suspensions=(suspension(expected.symbol, state),),
    )

    assert report.status is QualityStatus.AMBER


@pytest.mark.parametrize(
    "state",
    [
        SuspensionState.INTRADAY_SUSPENSION,
        SuspensionState.RESUMPTION,
    ],
)
def test_intraday_or_resumption_cannot_explain_missing_bar(
    state: SuspensionState,
) -> None:
    expected = security("600000.SH")

    report = validate(
        expected=(expected,),
        bars=(),
        suspensions=(suspension(expected.symbol, state),),
    )

    assert report.status is QualityStatus.RED
    assert codes(report) == ("MISSING_DAILY_BAR",)


def test_expected_universe_itself_must_be_unique_active_and_available() -> None:
    unavailable = security("600000.SH", available=False)

    with pytest.raises(SilverStorageError, match="RED"):
        expected_snapshot((unavailable, unavailable))


@pytest.mark.parametrize("primary_provider", ["", "Primary", "fallback-provider"])
def test_primary_provider_name_is_strict(primary_provider: str) -> None:
    snapshot = expected_snapshot((security("600000.SH"),))
    with pytest.raises(ValueError, match="canonical lower-case"):
        validate_daily_market_completeness(
            expected_universe=snapshot,
            bars=(),
            suspensions=(),
            primary_provider=primary_provider,
        )


def test_trade_date_rejects_datetime_subclass(tmp_path: Path) -> None:
    security_dataset, calendar_dataset = _publish_reference_sources(
        tmp_path,
        (security("600000.SH"),),
    )
    invalid_trade_date: Any = datetime(2026, 9, 1, tzinfo=UTC)
    with pytest.raises(TypeError, match="exact date"):
        load_expected_universe_snapshot(
            security_master_manifest_path=security_dataset.manifest_path,
            security_master_manifest_sha256=security_dataset.manifest_sha256,
            calendar_manifest_path=calendar_dataset.manifest_path,
            calendar_manifest_sha256=calendar_dataset.manifest_sha256,
            decision_time=DECISION_TIME,
            trade_date=invalid_trade_date,
        )


def test_direct_or_deserialized_subset_cannot_masquerade_as_verified() -> None:
    record = security("600000.SH")
    verified = expected_snapshot((record,))
    unverified = ExpectedUniverseSnapshot.model_validate(verified.model_dump(mode="python"))

    with pytest.raises(ValueError, match="not manifest-attested"):
        validate_daily_market_completeness(
            expected_universe=unverified,
            bars=(bar(record.symbol),),
            suspensions=(),
            primary_provider=PRIMARY,
        )


@pytest.mark.parametrize("field", ["security_master_version", "calendar_version"])
def test_snapshot_version_tampering_is_rejected(field: str) -> None:
    record = security("600000.SH")
    snapshot = expected_snapshot((record,))
    tampered = snapshot.model_copy(update={field: "f" * 64})

    with pytest.raises(ValueError, match="modified after validation"):
        validate_daily_market_completeness(
            expected_universe=tampered,
            bars=(bar(record.symbol),),
            suspensions=(),
            primary_provider=PRIMARY,
        )


def test_snapshot_universe_hash_tampering_is_rejected() -> None:
    record = security("600000.SH")
    snapshot = expected_snapshot((record,))
    tampered = snapshot.model_copy(update={"universe_hash": "0" * 64})

    with pytest.raises(ValueError, match="modified after validation"):
        validate_daily_market_completeness(
            expected_universe=tampered,
            bars=(bar(record.symbol),),
            suspensions=(),
            primary_provider=PRIMARY,
        )


def test_closed_supported_exchange_is_verified_not_marked_unsupported() -> None:
    record = security("600000.SH")
    snapshot = expected_snapshot(
        (record,),
        requested_exchanges=(Exchange.SSE,),
        open_exchanges=(),
    )

    report = validate_daily_market_completeness(
        expected_universe=snapshot,
        bars=(),
        suspensions=(),
        primary_provider=PRIMARY,
    )

    assert snapshot.covered_exchanges == (Exchange.SSE,)
    assert snapshot.unsupported_exchanges == ()
    assert snapshot.open_exchanges == ()
    assert snapshot.records == ()
    assert snapshot.coverage_status is UniverseCoverageStatus.SCOPED
    assert report.status is QualityStatus.AMBER
    assert codes(report) == ()


def test_missing_supported_calendar_row_is_a_hard_failure(tmp_path: Path) -> None:
    security_dataset, calendar_dataset = _publish_reference_sources(
        tmp_path,
        (security("600000.SH"),),
        included_exchanges=(Exchange.SSE,),
        open_exchanges=(Exchange.SSE,),
    )

    with pytest.raises(DataQualityError) as error:
        load_expected_universe_snapshot(
            security_master_manifest_path=security_dataset.manifest_path,
            security_master_manifest_sha256=security_dataset.manifest_sha256,
            calendar_manifest_path=calendar_dataset.manifest_path,
            calendar_manifest_sha256=calendar_dataset.manifest_sha256,
            decision_time=DECISION_TIME,
            trade_date=TRADE_DATE,
            exchanges=(Exchange.SSE, Exchange.SZSE),
        )

    assert tuple(issue.code for issue in error.value.report.issues) == (
        "calendar.missing_decision_date",
    )


def test_bse_is_explicitly_policy_unsupported_and_never_full_market() -> None:
    snapshot = expected_snapshot((security("600000.SH"),))

    assert snapshot.coverage_status is UniverseCoverageStatus.DEGRADED
    assert snapshot.full_a_share is False
    assert snapshot.covered_exchanges == (Exchange.SSE, Exchange.SZSE)
    assert snapshot.unsupported_exchanges == (Exchange.BSE,)
    assert snapshot.coverage_policy.policy_hash
    assert snapshot.warning_codes == ("EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE:BSE",)


def test_mixed_bar_and_suspension_runs_are_checked_independently() -> None:
    first = security("600000.SH")
    second = security("000001.SZ")
    snapshot = expected_snapshot((first, second))

    mixed_bars = validate_daily_market_completeness(
        expected_universe=snapshot,
        bars=(
            bar(first.symbol, run_id="bar-run-a"),
            bar(second.symbol, run_id="bar-run-b"),
        ),
        suspensions=(),
        primary_provider=PRIMARY,
    )
    mixed_suspensions = validate_daily_market_completeness(
        expected_universe=snapshot,
        bars=(),
        suspensions=(
            suspension(first.symbol, run_id="suspension-run-a"),
            suspension(second.symbol, run_id="suspension-run-b"),
        ),
        primary_provider=PRIMARY,
    )
    independent_runs = validate_daily_market_completeness(
        expected_universe=snapshot,
        bars=(bar(first.symbol, run_id="bar-run"),),
        suspensions=(suspension(second.symbol, run_id="suspension-run"),),
        primary_provider=PRIMARY,
    )

    assert codes(mixed_bars) == ("MIXED_DAILY_BAR_INGESTION_RUNS",)
    assert codes(mixed_suspensions) == ("MIXED_SUSPENSION_INGESTION_RUNS",)
    assert codes(independent_runs) == ()
    assert independent_runs.status is QualityStatus.AMBER


def test_snapshot_is_deterministic_for_source_row_order() -> None:
    first = security("600000.SH")
    second = security("000001.SZ")

    forward = expected_snapshot((first, second))
    reverse = expected_snapshot((second, first))

    assert forward.records == reverse.records
    assert forward.symbols == reverse.symbols
    assert forward.universe_hash == reverse.universe_hash
    assert forward.universe_count == reverse.universe_count == 2


def test_snapshot_builder_fails_closed_on_pit_unavailable_security(tmp_path: Path) -> None:
    late = security("600000.SH").model_copy(
        update={
            "pit": pit(
                TRADE_DATE,
                provider="fixture",
                event_time_of_day=time(15),
            ).model_copy(
                update={
                    "available_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=1),
                    "observed_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=2),
                    "ingested_at": DECISION_TIME.astimezone(UTC) + timedelta(minutes=3),
                }
            )
        }
    )
    security_dataset, calendar_dataset = _publish_reference_sources(tmp_path, (late,))

    with pytest.raises(DataQualityError) as error:
        load_expected_universe_snapshot(
            security_master_manifest_path=security_dataset.manifest_path,
            security_master_manifest_sha256=security_dataset.manifest_sha256,
            calendar_manifest_path=calendar_dataset.manifest_path,
            calendar_manifest_sha256=calendar_dataset.manifest_sha256,
            decision_time=DECISION_TIME,
            trade_date=TRADE_DATE,
        )

    assert "PIT_RECORD_UNAVAILABLE" in {issue.code for issue in error.value.report.issues}
