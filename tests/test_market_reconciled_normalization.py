from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers.baostock import (
    BAOSTOCK_DAILY_COLUMNS,
    BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1,
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
)
from ashare_decision_engine.data.normalizers.tushare_market import TUSHARE_DAILY_COLUMNS
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage.bronze import (
    LoadedBronzeResult,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationIntegrityError,
    ReplayedReconciledDailyBarNormalization,
    derive_daily_bar_reconciliation,
)
from ashare_decision_engine.storage.partitioned_manifest import BatchScope, PartitionKey

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 7, 5, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 1, 7, 10, tzinfo=UTC)
SYMBOLS = ("000001.SZ", "600000.SH")

PRIMARY_ROWS: tuple[dict[str, object], ...] = (
    {
        "ts_code": "000001.SZ",
        "trade_date": "20260901",
        "open": "10.00",
        "high": "11.00",
        "low": "9.00",
        "close": "10.00",
        "pre_close": "10.00",
        "vol": "100",
        "amount": "100",
    },
    {
        "ts_code": "600000.SH",
        "trade_date": "20260901",
        "open": "10.00",
        "high": "11.00",
        "low": "9.00",
        "close": "10.00",
        "pre_close": "10.00",
        "vol": "100",
        "amount": "100",
    },
)

SECONDARY_ROWS: tuple[dict[str, object], ...] = (
    {
        "date": "2026-09-01",
        "code": "sz.000001",
        "open": "10.00",
        "high": "11.00",
        "low": "9.00",
        "close": "10.00",
        "preclose": "10.00",
        "volume": "10000",
        "amount": "100000",
        "adjustflag": "3",
        "tradestatus": "1",
    },
    {
        "date": "2026-09-01",
        "code": "sh.600000",
        "open": "10.00",
        "high": "11.00",
        "low": "9.00",
        "close": "10.00",
        "preclose": "10.00",
        "volume": "10000",
        "amount": "100000",
        "adjustflag": "3",
        "tradestatus": "1",
    },
)


def _layout(root: Path) -> LakeLayout:
    return LakeLayout(
        root=root / "data",
        artifacts_root=root / "artifacts",
        state_db=root / "data/state/state.sqlite3",
    )


def _result(
    *,
    provider: str,
    run_id: str,
    rows: tuple[dict[str, object], ...],
    symbols: tuple[str, ...],
    start_date: date = TRADE_DATE,
    end_date: date = TRADE_DATE,
    options: dict[str, object] | None = None,
    as_of: datetime | None = None,
    observed_at: datetime = OBSERVED_AT,
    source_schema_version: str | None = None,
    source_header_evidence: SourceHeaderEvidence | None = None,
) -> ProviderResult:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=start_date,
        end_date=end_date,
        symbols=symbols,
        as_of=as_of,
        options=(
            {}
            if provider == "tushare"
            else {"frequency": "d", "adjustflag": "3"}
            if options is None
            else options
        ),
    )
    columns = (
        tuple(TUSHARE_DAILY_COLUMNS)
        if provider == "tushare"
        else tuple(sorted(BAOSTOCK_DAILY_COLUMNS))
    )
    version = (
        "tushare.daily.unadjusted.source.v1"
        if provider == "tushare"
        else BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
    )
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=columns,
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            if source_header_evidence is None
            else source_header_evidence
        ),
        rows=rows,
        request_id=run_id,
        source_schema_version=version if source_schema_version is None else source_schema_version,
    )


def _primary_result(
    *,
    rows: tuple[dict[str, object], ...] = PRIMARY_ROWS,
    symbols: tuple[str, ...] = SYMBOLS,
    **updates: Any,
) -> ProviderResult:
    return _result(
        provider="tushare",
        run_id="run-primary",
        rows=rows,
        symbols=symbols,
        **updates,
    )


def _secondary_result(
    *,
    rows: tuple[dict[str, object], ...] = SECONDARY_ROWS,
    provider: str = "baostock",
    symbols: tuple[str, ...] = SYMBOLS,
    **updates: Any,
) -> ProviderResult:
    return _result(
        provider=provider,
        run_id="run-secondary",
        rows=rows,
        symbols=symbols,
        **updates,
    )


def _load(layout: LakeLayout, result: ProviderResult) -> LoadedBronzeResult:
    published = publish_bronze_result(layout=layout, result=result)
    return load_bronze_result(layout.root, published.reference)


def _scope(
    *,
    start_date: date = TRADE_DATE,
    end_date: date = TRADE_DATE,
) -> BatchScope:
    return BatchScope(
        start_date=start_date,
        end_date=end_date,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=None,
        symbols=SYMBOLS,
        full_expected_universe=False,
    )


def _sources(
    root: Path,
    *,
    primary_result: ProviderResult | None = None,
    secondary_result: ProviderResult | None = None,
) -> tuple[LoadedBronzeResult, LoadedBronzeResult]:
    layout = _layout(root)
    primary = _load(layout, _primary_result() if primary_result is None else primary_result)
    secondary = _load(
        layout,
        _secondary_result() if secondary_result is None else secondary_result,
    )
    return primary, secondary


def _derive(
    primary: LoadedBronzeResult,
    secondary: LoadedBronzeResult,
    *,
    primary_run_id: str = "run-primary",
    secondary_run_id: str = "run-secondary",
    source_runs: tuple[Any, ...] | None = None,
    bronze_results: tuple[LoadedBronzeResult, ...] | None = None,
    scope: BatchScope | None = None,
    created_at: datetime = CREATED_AT,
) -> ReplayedReconciledDailyBarNormalization:
    exact_source_runs = tuple(
        sorted(
            (primary.source_lineage, secondary.source_lineage),
            key=lambda lineage: lineage.sort_key,
        )
    )
    return derive_daily_bar_reconciliation(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=exact_source_runs if source_runs is None else source_runs,
        bronze_results=(primary, secondary) if bronze_results is None else bronze_results,
        scope=_scope() if scope is None else scope,
        expected_universe=None,
        created_at=created_at,
    )


def test_exact_two_bronze_replay_is_green_primary_only_and_fully_retained(
    tmp_path: Path,
) -> None:
    primary, secondary = _sources(tmp_path)

    replayed = _derive(
        primary,
        secondary,
        bronze_results=(secondary, primary),
    )

    assert replayed.primary.primary_source == primary
    assert replayed.secondary_source == secondary
    assert replayed.secondary_normalizer_version == BAOSTOCK_DAILY_CROSS_CHECK_ALL_IN_SCOPE_V1
    assert tuple(record.symbol for record in replayed.secondary_records) == SYMBOLS
    assert replayed.result.accepted_records == tuple(
        record for record in replayed.result.accepted_records if record.pit.provider == "tushare"
    )
    assert replayed.report == replayed.result.report
    assert replayed.report.status is QualityStatus.GREEN
    assert replayed.report.primary_row_count == 2
    assert replayed.report.secondary_row_count == 2
    assert replayed.report.matched_row_count == 2


def test_substantive_conflict_returns_red_without_filtering_primary(tmp_path: Path) -> None:
    changed = tuple(
        row if row["code"] != "sh.600000" else {**row, "close": "10.02"} for row in SECONDARY_ROWS
    )
    primary, secondary = _sources(
        tmp_path,
        secondary_result=_secondary_result(rows=changed),
    )

    replayed = _derive(primary, secondary)

    assert replayed.report.status is QualityStatus.RED
    assert replayed.report.conflict_count == 1
    assert replayed.report.conflicts[0].record_key == "600000.SH|2026-09-01"
    assert tuple(record.symbol for record in replayed.result.accepted_records) == SYMBOLS
    assert all(record.pit.provider == "tushare" for record in replayed.result.accepted_records)


@pytest.mark.parametrize("empty", [False, True])
def test_missing_or_attested_empty_secondary_returns_amber(
    tmp_path: Path,
    empty: bool,
) -> None:
    rows = () if empty else (SECONDARY_ROWS[1],)
    primary, secondary = _sources(
        tmp_path,
        secondary_result=_secondary_result(rows=rows),
    )

    replayed = _derive(primary, secondary)

    assert replayed.report.status is QualityStatus.AMBER
    assert replayed.report.secondary_row_count == len(rows)
    assert replayed.report.missing_secondary_count == 2 - len(rows)
    assert len(replayed.secondary_records) == len(rows)


def test_observed_empty_secondary_is_not_an_attested_empty_projection(tmp_path: Path) -> None:
    primary, secondary = _sources(
        tmp_path,
        secondary_result=_secondary_result(
            rows=(),
            source_header_evidence=SourceHeaderEvidence.OBSERVED,
        ),
    )

    with pytest.raises(MarketNormalizationIntegrityError, match="deterministic BaoStock"):
        _derive(primary, secondary)


def test_raw_provider_row_order_and_bronze_argument_order_do_not_change_report(
    tmp_path: Path,
) -> None:
    first_primary, first_secondary = _sources(tmp_path / "forward")
    reverse_primary, reverse_secondary = _sources(
        tmp_path / "reverse",
        primary_result=_primary_result(rows=tuple(reversed(PRIMARY_ROWS))),
        secondary_result=_secondary_result(rows=tuple(reversed(SECONDARY_ROWS))),
    )

    forward = _derive(first_primary, first_secondary)
    reverse = _derive(
        reverse_primary,
        reverse_secondary,
        bronze_results=(reverse_secondary, reverse_primary),
    )

    assert reverse.report == forward.report
    assert reverse.result.accepted_records == forward.result.accepted_records


def test_swapped_or_duplicate_role_ids_fail_closed(tmp_path: Path) -> None:
    primary, secondary = _sources(tmp_path)

    with pytest.raises(MarketNormalizationIntegrityError, match="primary Bronze provider"):
        _derive(
            primary,
            secondary,
            primary_run_id="run-secondary",
            secondary_run_id="run-primary",
        )
    with pytest.raises(MarketNormalizationIntegrityError, match="must be distinct"):
        _derive(
            primary,
            secondary,
            secondary_run_id="run-primary",
        )


def test_duplicate_missing_or_extra_exact_sources_fail_closed(tmp_path: Path) -> None:
    primary, secondary = _sources(tmp_path)
    canonical = tuple(
        sorted(
            (primary.source_lineage, secondary.source_lineage),
            key=lambda lineage: lineage.sort_key,
        )
    )

    with pytest.raises(MarketNormalizationIntegrityError, match="duplicate Bronze manifest"):
        _derive(
            primary,
            secondary,
            source_runs=(primary.source_lineage, primary.source_lineage),
            bronze_results=(primary, primary),
        )
    with pytest.raises(MarketNormalizationIntegrityError, match="exactly cover"):
        _derive(primary, secondary, bronze_results=(primary,))
    with pytest.raises(MarketNormalizationIntegrityError, match="duplicate exact manifest"):
        _derive(
            primary,
            secondary,
            source_runs=canonical,
            bronze_results=(primary, secondary, secondary),
        )


def test_wrong_secondary_provider_or_source_schema_fails_closed(tmp_path: Path) -> None:
    primary, wrong_provider = _sources(
        tmp_path / "provider",
        secondary_result=_secondary_result(provider="fixture"),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="BaoStock lineage"):
        _derive(primary, wrong_provider)

    primary, wrong_schema = _sources(
        tmp_path / "schema",
        secondary_result=_secondary_result(source_schema_version="baostock.daily.source.v0"),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="immutable BaoStock daily schema"):
        _derive(primary, wrong_schema)


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"start_date": TRADE_DATE - timedelta(days=1)}, "request dates"),
        ({"end_date": TRADE_DATE + timedelta(days=1)}, "request dates"),
        ({"symbols": ("600000.SH",)}, "request symbols"),
        ({"symbols": tuple(reversed(SYMBOLS))}, "request symbols"),
        ({"options": {"frequency": "d", "adjustflag": "2"}}, "request options"),
        ({"options": {"frequency": "d", "adjustflag": "3", "extra": "x"}}, "request options"),
        ({"as_of": OBSERVED_AT}, "as_of=None"),
    ],
)
def test_secondary_raw_request_must_exactly_match_replayed_primary_scope(
    tmp_path: Path,
    update: dict[str, Any],
    message: str,
) -> None:
    primary, secondary = _sources(
        tmp_path,
        secondary_result=_secondary_result(**update),
    )

    with pytest.raises(MarketNormalizationIntegrityError, match=message):
        _derive(primary, secondary)


@pytest.mark.parametrize(
    ("row_update", "message"),
    [
        ({"date": "2026-08-31"}, "deterministic BaoStock"),
        ({"code": "sz.000002"}, "deterministic BaoStock"),
    ],
)
def test_secondary_row_scope_attacks_fail_in_exact_normalizer(
    tmp_path: Path,
    row_update: dict[str, object],
    message: str,
) -> None:
    rows = ({**SECONDARY_ROWS[0], **row_update}, SECONDARY_ROWS[1])
    primary, secondary = _sources(
        tmp_path,
        secondary_result=_secondary_result(rows=rows),
    )

    with pytest.raises(MarketNormalizationIntegrityError, match=message):
        _derive(primary, secondary)


def test_duplicate_secondary_rows_fail_in_normalizer(tmp_path: Path) -> None:
    rows = (SECONDARY_ROWS[0], SECONDARY_ROWS[0], SECONDARY_ROWS[1])
    primary, secondary = _sources(
        tmp_path,
        secondary_result=_secondary_result(rows=rows),
    )

    with pytest.raises(MarketNormalizationIntegrityError, match="deterministic BaoStock"):
        _derive(primary, secondary)


def test_future_bronze_observation_and_multiday_scope_fail_before_reconciliation(
    tmp_path: Path,
) -> None:
    primary, future_secondary = _sources(
        tmp_path / "future",
        secondary_result=_secondary_result(observed_at=CREATED_AT + timedelta(seconds=1)),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="created_at precedes"):
        _derive(primary, future_secondary)

    primary, secondary = _sources(tmp_path / "scope")
    with pytest.raises(MarketNormalizationIntegrityError, match="single-day"):
        _derive(
            primary,
            secondary,
            scope=_scope(end_date=TRADE_DATE + timedelta(days=1)),
        )


def test_loaded_bronze_result_tampering_cannot_cross_exact_lineage(tmp_path: Path) -> None:
    primary, secondary = _sources(tmp_path)
    tampered_result = secondary.result.model_copy(
        update={"observed_at": secondary.result.observed_at + timedelta(seconds=1)}
    )
    tampered = replace(secondary, result=tampered_result)

    with pytest.raises(MarketNormalizationIntegrityError, match="exactly reproduce"):
        _derive(primary, tampered)


def test_source_runs_must_retain_canonical_order(tmp_path: Path) -> None:
    primary, secondary = _sources(tmp_path)

    with pytest.raises(MarketNormalizationIntegrityError, match="canonical order"):
        _derive(
            primary,
            secondary,
            source_runs=(secondary.source_lineage, primary.source_lineage),
        )
