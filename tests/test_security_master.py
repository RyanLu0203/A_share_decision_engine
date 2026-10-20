from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
    SecurityType,
    listed_universe_at,
    validate_security_master_history,
)


def _pit(*, available_at: datetime | None = None) -> PITMetadata:
    return PITMetadata(
        event_time=datetime(2020, 1, 1, tzinfo=UTC),
        available_at=(
            datetime(2019, 12, 31, 8, tzinfo=UTC) if available_at is None else available_at
        ),
        observed_at=datetime(2026, 9, 1, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 1, 0, 1, tzinfo=UTC),
        provider="tushare",
        ingestion_run_id="run-security-master",
    )


def _record(**overrides: Any) -> SecurityMasterRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "provider_symbols": (ProviderSymbol(provider="tushare", symbol="600000.SH"),),
        "exchange": Exchange.SSE,
        "board": Board.MAIN,
        "security_type": SecurityType.A_SHARE,
        "list_date": date(2020, 1, 1),
        "delist_date": None,
        "effective_name": "浦发银行",
        "listing_status": ListingStatus.LISTED,
        "risk_warning_status": RiskWarningStatus.NORMAL,
        "lot_size": 100,
        "effective_from": date(2020, 1, 1),
        "effective_to": None,
        "pit": _pit(),
    }
    values.update(overrides)
    return SecurityMasterRecord(**values)


def test_historical_universe_excludes_future_listing_and_is_sorted() -> None:
    current = _record(symbol="600000.SH")
    future = _record(
        symbol="000001.SZ",
        provider_symbols=(ProviderSymbol(provider="tushare", symbol="000001.SZ"),),
        exchange=Exchange.SZSE,
        board=Board.MAIN,
        list_date=date(2025, 1, 1),
        effective_from=date(2025, 1, 1),
    )

    universe = listed_universe_at(
        (future, current),
        datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
    )

    assert tuple(record.symbol for record in universe) == ("600000.SH",)


def test_delisted_security_is_kept_before_exclusive_delist_date() -> None:
    record = _record(
        delist_date=date(2022, 1, 1),
        effective_to=date(2022, 1, 1),
    )

    before = listed_universe_at(
        (record,),
        datetime(2021, 12, 31, 1, tzinfo=UTC),
    )
    after = listed_universe_at(
        (record,),
        datetime(2022, 1, 1, 1, tzinfo=UTC),
    )

    assert tuple(item.symbol for item in before) == ("600000.SH",)
    assert after == ()


def test_name_and_st_transition_uses_half_open_intervals() -> None:
    normal = _record(
        effective_name="示例股份",
        effective_to=date(2020, 6, 1),
    )
    st = _record(
        effective_name="ST示例",
        risk_warning_status=RiskWarningStatus.ST,
        effective_from=date(2020, 6, 1),
        pit=_pit(available_at=datetime(2020, 5, 31, 8, tzinfo=UTC)),
    )

    before = listed_universe_at(
        (st, normal),
        datetime(2020, 5, 31, 1, tzinfo=UTC),
    )
    boundary = listed_universe_at(
        (normal, st),
        datetime(2020, 6, 1, 1, tzinfo=UTC),
    )

    assert before[0].effective_name == "示例股份"
    assert boundary[0].effective_name == "ST示例"
    assert boundary[0].risk_warning_status is RiskWarningStatus.ST


def test_st_security_remains_in_legal_universe() -> None:
    st = _record(
        effective_name="*ST示例",
        risk_warning_status=RiskWarningStatus.STAR_ST,
    )

    assert listed_universe_at(
        (st,),
        datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
    ) == (st,)


def test_record_not_available_by_decision_time_fails_closed() -> None:
    record = _record(pit=_pit(available_at=datetime(2024, 1, 2, 1, tzinfo=UTC)))

    with pytest.raises(DataQualityError, match="PIT_RECORD_UNAVAILABLE") as error:
        listed_universe_at(
            (record,),
            datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
        )

    assert error.value.report.status is QualityStatus.RED


def test_missing_availability_is_a_hard_quality_failure() -> None:
    missing = PITMetadata(
        event_time=datetime(2020, 1, 1, tzinfo=UTC),
        available_at=None,
        observed_at=datetime(2026, 9, 1, tzinfo=UTC),
        ingested_at=datetime(2026, 9, 1, 0, 1, tzinfo=UTC),
        provider="tushare",
        ingestion_run_id="run-missing-availability",
    )
    report = validate_security_master_history((_record(pit=missing),))

    assert report.status is QualityStatus.RED
    assert {issue.code for issue in report.issues} == {"MISSING_AVAILABLE_AT"}


def test_empty_security_master_is_a_hard_quality_failure() -> None:
    report = validate_security_master_history(())

    assert report.status is QualityStatus.RED
    assert tuple(issue.code for issue in report.issues) == ("EMPTY_DATASET",)


@pytest.mark.parametrize(
    "records, expected_code",
    [
        (lambda: (_record(), _record()), "DUPLICATE_PRIMARY_KEY"),
        (
            lambda: (
                _record(effective_to=date(2021, 1, 1)),
                _record(effective_from=date(2020, 6, 1)),
            ),
            "OVERLAPPING_EFFECTIVE_INTERVAL",
        ),
        (
            lambda: (
                _record(effective_to=date(2020, 5, 1)),
                _record(effective_from=date(2020, 6, 1)),
            ),
            "LISTED_HISTORY_GAP",
        ),
    ],
)
def test_history_quality_rejects_duplicate_overlap_and_gap(
    records: Any,
    expected_code: str,
) -> None:
    report = validate_security_master_history(records())

    assert report.status is QualityStatus.RED
    assert expected_code in {issue.code for issue in report.issues}


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"symbol": "600000.SZ"}, "suffix does not match exchange"),
        ({"board": Board.CHINEXT}, "board is not valid for exchange"),
        ({"delist_date": date(2020, 1, 1)}, "later than list_date"),
        ({"effective_to": date(2020, 1, 1)}, "later than effective_from"),
    ],
)
def test_record_rejects_invalid_identity_and_dates(
    overrides: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(pydantic.ValidationError, match=message):
        _record(**overrides)


def test_provider_symbols_are_unique_and_deterministically_ordered() -> None:
    record = _record(
        provider_symbols=(
            ProviderSymbol(provider="tushare", symbol="600000.SH"),
            ProviderSymbol(provider="akshare", symbol="600000"),
        )
    )

    assert tuple(item.provider for item in record.provider_symbols) == ("akshare", "tushare")
    with pytest.raises(pydantic.ValidationError, match="at most one symbol per provider"):
        _record(
            provider_symbols=(
                ProviderSymbol(provider="tushare", symbol="600000.SH"),
                ProviderSymbol(provider="tushare", symbol="600000"),
            )
        )


def test_shanghai_date_is_derived_from_aware_decision_time() -> None:
    record = _record(pit=_pit(available_at=datetime(2019, 12, 31, 16, 15, tzinfo=UTC)))

    universe = listed_universe_at(
        (record,),
        datetime(2019, 12, 31, 16, 30, tzinfo=UTC),
    )

    assert universe == (record,)


def test_naive_decision_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        listed_universe_at((_record(),), datetime(2024, 1, 2, 8, 30))


def test_exchange_filter_does_not_reclassify_securities() -> None:
    sse = _record()
    szse = _record(
        symbol="000001.SZ",
        provider_symbols=(ProviderSymbol(provider="tushare", symbol="000001.SZ"),),
        exchange=Exchange.SZSE,
        board=Board.MAIN,
    )

    result = listed_universe_at(
        (szse, sse),
        datetime(2024, 1, 2, 0, 30, tzinfo=UTC),
        exchanges=(Exchange.SZSE,),
    )

    assert result == (szse,)


def test_security_record_is_frozen_and_rejects_unknown_fields() -> None:
    record = _record()
    with pytest.raises(pydantic.ValidationError, match="frozen"):
        record.effective_name = "changed"
    with pytest.raises(pydantic.ValidationError, match="Extra inputs"):
        _record(unexpected=True)
