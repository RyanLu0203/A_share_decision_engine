from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    PITMetadata,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.market_data import DailyBarRecord
from ashare_decision_engine.data.normalizers.baostock import (
    BAOSTOCK_DAILY_COLUMNS,
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
)
from ashare_decision_engine.data.normalizers.common import schema_fingerprint
from ashare_decision_engine.data.normalizers.tushare_market import (
    TUSHARE_DAILY_COLUMNS,
    TUSHARE_SUSPENSION_COLUMNS,
)
from ashare_decision_engine.data.quality import QualityIssue, QualityReport, QualitySeverity
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage import registry as registry_storage
from ashare_decision_engine.storage.bronze import (
    PublishedBronzeResult,
    publish_bronze_result,
)
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchIntegrityError,
    MarketBatchWriteContext,
    PublishedMarketBatch,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_commit import (
    MarketDatasetCommitIntegrityError,
    MarketDatasetCommitWriteContext,
    PublishedMarketDatasetCommit,
    publish_market_dataset_commit,
)
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DatasetOperation,
    PartitionKey,
    QualityEvidence,
    ReconciledBatchManifest,
    SourceRunLineage,
)
from ashare_decision_engine.storage.partitioned_market import (
    MarketPartitionWriteContext,
    PublishedMarketPartition,
    publish_market_partition,
)
from ashare_decision_engine.storage.quality_artifact import (
    quality_report_summary,
    write_quality_report,
)
from ashare_decision_engine.storage.registry import (
    DatasetRegistrationResult,
    DatasetRegistryConflictError,
    DatasetRegistryError,
    ProviderRunStart,
    complete_provider_run,
    register_market_dataset_commit,
    start_provider_run,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
TRADE_DATE = date(2026, 9, 1)
PARTITION = PartitionKey(year=2026, month=9)
NORMALIZER_VERSION = "tushare.daily.unadjusted.primary-all-in-scope.v1"
CODE_COMMIT = "commit-fixture"
CONFIG_HASH = "config-fixture"


@dataclass(frozen=True, slots=True)
class RunMeta:
    run_id: str
    provider: str
    request_hash: str
    schema_fingerprint: str
    started_at: datetime
    expected_rows: int
    symbols: tuple[str, ...]
    source_row_count: int | None = None


@dataclass(frozen=True, slots=True)
class MarketCommitFixture:
    layout: LakeLayout
    published: PublishedMarketDatasetCommit
    batch: PublishedMarketBatch
    partition: PublishedMarketPartition | None
    rows: tuple[DailyBarRecord, ...]
    primary: RunMeta
    supporting: tuple[RunMeta, ...]
    ended_at: datetime


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    state_connection = connect_legacy_state_database(tmp_path / "state/registry.sqlite3")
    initialize_state_database(state_connection)
    try:
        yield state_connection
    finally:
        state_connection.close()


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _bar(
    symbol: str,
    *,
    run_id: str,
    close: str = "10.50",
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
) -> DailyBarRecord:
    event = datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI)
    observed = event.astimezone(UTC) + timedelta(minutes=2) if observed_at is None else observed_at
    ingested = observed if ingested_at is None else ingested_at
    return DailyBarRecord(
        symbol=symbol,
        exchange=Exchange.SSE if symbol.endswith(".SH") else Exchange.SZSE,
        trade_date=TRADE_DATE,
        open=Decimal("10.00"),
        high=Decimal("10.80"),
        low=Decimal("9.90"),
        close=Decimal(close),
        pre_close=Decimal("9.95"),
        volume_shares=100_000,
        amount_cny=Decimal("1040000.00"),
        pit=PITMetadata(
            event_time=event,
            available_at=observed,
            observed_at=observed,
            ingested_at=ingested,
            provider="tushare",
            source_record_id=f"{symbol}/{TRADE_DATE.isoformat()}",
            ingestion_run_id=run_id,
        ),
    )


def _source_request(
    *,
    run_id: str,
    provider: str,
    symbols: tuple[str, ...],
) -> DataRequest:
    return DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=symbols,
        options=(
            {"frequency": "d", "adjustflag": "3"}
            if provider == "baostock"
            else {}
        ),
    )


def _run_meta(
    *,
    run_id: str,
    provider: str,
    started_at: datetime,
    expected_rows: int,
    symbols: tuple[str, ...] = ("600000.SH",),
    source_row_count: int | None = None,
) -> RunMeta:
    request = _source_request(run_id=run_id, provider=provider, symbols=symbols)
    source_schema_version = (
        "tushare.daily.unadjusted.source.v1"
        if provider == "tushare"
        else BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
        if provider == "baostock"
        else f"{provider}.daily-bar.source.v1"
    )
    columns = (
        TUSHARE_DAILY_COLUMNS
        if provider == "tushare"
        else BAOSTOCK_DAILY_COLUMNS
        if provider == "baostock"
        else frozenset({"raw_row"})
    )
    return RunMeta(
        run_id=run_id,
        provider=provider,
        request_hash=request_fingerprint(request),
        schema_fingerprint=schema_fingerprint(
            provider=provider,
            dataset=DatasetName.DAILY_BAR,
            source_schema_version=source_schema_version,
            columns=columns,
        ),
        started_at=started_at,
        expected_rows=expected_rows,
        symbols=symbols,
        source_row_count=source_row_count,
    )


def _lineage(
    layout: LakeLayout,
    meta: RunMeta,
    *,
    observed_at: datetime,
) -> SourceRunLineage:
    request = _source_request(
        run_id=meta.run_id,
        provider=meta.provider,
        symbols=meta.symbols,
    )
    source_row_count = (
        meta.expected_rows if meta.source_row_count is None else meta.source_row_count
    )
    if meta.provider == "tushare":
        rows = tuple(
            {
                "ts_code": symbol,
                "trade_date": TRADE_DATE.strftime("%Y%m%d"),
                "open": "10.00",
                "high": "10.80",
                "low": "9.90",
                "close": "10.50",
                "pre_close": "9.95",
                "vol": "1000",
                "amount": "1040",
            }
            for symbol in meta.symbols[:source_row_count]
        )
        source_columns = tuple(sorted(TUSHARE_DAILY_COLUMNS))
        source_schema_version = "tushare.daily.unadjusted.source.v1"
    elif meta.provider == "baostock":
        rows = tuple(
            {
                "date": TRADE_DATE.isoformat(),
                "code": (
                    f"sh.{symbol[:6]}"
                    if symbol.endswith(".SH")
                    else f"sz.{symbol[:6]}"
                ),
                "open": "10.00",
                "high": "10.80",
                "low": "9.90",
                "close": "10.50",
                "preclose": "9.95",
                "volume": "100000",
                "amount": "1040000",
                "adjustflag": "3",
                "tradestatus": "1",
            }
            for symbol in meta.symbols[:source_row_count]
        )
        source_columns = tuple(sorted(BAOSTOCK_DAILY_COLUMNS))
        source_schema_version = BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
    else:
        rows = tuple({"raw_row": f"{meta.run_id}:{index}"} for index in range(source_row_count))
        source_columns = ("raw_row",)
        source_schema_version = f"{meta.provider}.daily-bar.source.v1"
    result = ProviderResult(
        provider=meta.provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=source_columns,
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=rows,
        request_id=meta.run_id,
        source_schema_version=source_schema_version,
    )
    published = publish_bronze_result(layout=layout, result=result)
    assert published.source_lineage.request_fingerprint == meta.request_hash
    assert published.source_lineage.source_schema_fingerprint == meta.schema_fingerprint
    return published.source_lineage


def _empty_table() -> pa.Table:
    return pa.Table.from_pylist([], schema=DAILY_BAR_SPEC.arrow_schema)


def _table(rows: tuple[DailyBarRecord, ...]) -> pa.Table:
    if not rows:
        return _empty_table()
    return market_records_to_arrow_table(rows, spec=DAILY_BAR_SPEC)


def _partition_quality(layout: LakeLayout, *, row_count: int) -> QualityEvidence:
    report = write_quality_report(
        layout.silver,
        QualityReport(dataset=DatasetName.DAILY_BAR, row_count=row_count),
    )
    return QualityEvidence(
        summary=quality_report_summary(report.report),
        report=report.ref,
        expected_rows=row_count,
        observed_rows=row_count,
        accepted_rows=row_count,
        rejected_rows=0,
    )


def _build_commit(
    layout: LakeLayout,
    *,
    run_id: str,
    sequence: int,
    new_symbols: tuple[str, ...],
    parent: MarketCommitFixture | None = None,
    supporting: tuple[RunMeta, ...] = (),
    reconciliation_secondary_run_id: str | None = None,
    batch_quality_issues: tuple[QualityIssue, ...] = (),
) -> MarketCommitFixture:
    batch_created_at = datetime(2026, 9, 2, 8 + sequence * 3, tzinfo=UTC)
    primary = _run_meta(
        run_id=run_id,
        provider="tushare",
        started_at=batch_created_at - timedelta(minutes=30),
        expected_rows=len(new_symbols),
        symbols=tuple(sorted(new_symbols or ("600000.SH",))),
    )
    primary_observed_at = batch_created_at - timedelta(minutes=1)
    new_rows = tuple(
        _bar(symbol, run_id=run_id, observed_at=primary_observed_at) for symbol in new_symbols
    )
    source_runs = tuple(
        sorted(
            (
                _lineage(
                    layout,
                    primary,
                    observed_at=primary_observed_at,
                ),
                *(
                    _lineage(
                        layout,
                        meta,
                        observed_at=meta.started_at + timedelta(minutes=1),
                    )
                    for meta in supporting
                ),
            ),
            key=lambda item: item.sort_key,
        )
    )
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=_table(new_rows),
        quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=len(new_rows),
            issues=batch_quality_issues,
        ),
        context=MarketBatchWriteContext(
            normalizer_version=NORMALIZER_VERSION,
            created_at=batch_created_at,
            source_runs=source_runs,
            primary_run_id=run_id,
            parent_dataset_version=(
                None if parent is None else parent.published.manifest.dataset_version
            ),
            scope=BatchScope(
                start_date=TRADE_DATE,
                end_date=TRADE_DATE,
                affected_partitions=(PARTITION,),
                expected_universe_snapshot=None,
                symbols=tuple(sorted(new_symbols or ("600000.SH",))),
                full_expected_universe=False,
            ),
            expected_rows=len(new_rows),
            daily_completeness=None,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
            reconciliation_secondary_run_id=reconciliation_secondary_run_id,
        ),
    )

    inherited_rows = () if parent is None else parent.rows
    full_rows = (*inherited_rows, *new_rows)
    changed_partitions: tuple[PublishedMarketPartition, ...]
    if full_rows:
        inherited_batches = (
            ()
            if parent is None or parent.partition is None
            else parent.partition.manifest.applied_batches
        )
        applied = {(reference.path, reference.sha256): reference for reference in inherited_batches}
        applied[(batch.reference.path, batch.reference.sha256)] = batch.reference
        partition = publish_market_partition(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            partition=PARTITION,
            table=_table(full_rows),
            context=MarketPartitionWriteContext(
                normalizer_version=NORMALIZER_VERSION,
                parent_partition_version=(
                    None
                    if parent is None or parent.partition is None
                    else parent.partition.reference.partition_version
                ),
                created_at=batch_created_at + timedelta(minutes=30),
                applied_batches=tuple(applied[key] for key in sorted(applied)),
                quality=_partition_quality(layout, row_count=len(full_rows)),
                code_commit=CODE_COMMIT,
                config_hash=CONFIG_HASH,
            ),
        )
        changed_partitions = (partition,)
    else:
        partition = None
        changed_partitions = ()

    commit_created_at = batch_created_at + timedelta(hours=1)
    published = publish_market_dataset_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        changed_partitions=changed_partitions,
        quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=len(full_rows),
        ),
        context=MarketDatasetCommitWriteContext(
            operation=(DatasetOperation.APPEND if parent is None else DatasetOperation.UPSERT),
            parent_commit=None if parent is None else parent.published.ref,
            trigger_batches=(batch.reference,),
            created_at=commit_created_at,
            normalizer_version=NORMALIZER_VERSION,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
        ),
    )
    return MarketCommitFixture(
        layout=layout,
        published=published,
        batch=batch,
        partition=partition,
        rows=full_rows,
        primary=primary,
        supporting=supporting,
        ended_at=commit_created_at + timedelta(minutes=30),
    )


def _build_reconciled_commit(
    layout: LakeLayout,
    *,
    empty_secondary: bool = False,
) -> MarketCommitFixture:
    secondary = _run_meta(
        run_id="run-reconciliation-secondary",
        provider="baostock",
        started_at=datetime(2026, 9, 2, 7, 35, tzinfo=UTC),
        expected_rows=1,
        symbols=("600000.SH",),
        source_row_count=0 if empty_secondary else 1,
    )
    fixture = _build_commit(
        layout,
        run_id="run-reconciliation-primary",
        sequence=0,
        new_symbols=("600000.SH",),
        supporting=(secondary,),
        reconciliation_secondary_run_id=secondary.run_id,
        batch_quality_issues=(
            (
                QualityIssue(
                    code="reconciliation_secondary_missing",
                    severity=QualitySeverity.WARNING,
                    message="BaoStock returned no same-scope corroborating row",
                ),
            )
            if empty_secondary
            else ()
        ),
    )
    assert type(fixture.batch.manifest) is ReconciledBatchManifest
    assert fixture.batch.reconciliation is not None
    return fixture


def _start(connection: sqlite3.Connection, meta: RunMeta) -> None:
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=meta.run_id,
            provider=meta.provider,
            dataset=DatasetName.DAILY_BAR,
            request_hash=meta.request_hash,
            started_at=meta.started_at,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
            expected_rows=meta.expected_rows,
        ),
    )


def _register(
    connection: sqlite3.Connection,
    fixture: MarketCommitFixture,
    *,
    primary_run_id: str | None = None,
    schema_fingerprint: str | None = None,
    received_rows: int | None = None,
    accepted_rows: int | None = None,
    rejected_rows: int = 0,
    last_successful_event_date: date = TRADE_DATE,
    ended_at: datetime | None = None,
) -> DatasetRegistrationResult:
    batch_quality = fixture.batch.manifest.quality
    return register_market_dataset_commit(
        connection,
        fixture.published,
        data_root=fixture.layout.root,
        spec=DAILY_BAR_SPEC,
        primary_run_id=primary_run_id or fixture.primary.run_id,
        ended_at=fixture.ended_at if ended_at is None else ended_at,
        received_rows=(batch_quality.observed_rows if received_rows is None else received_rows),
        accepted_rows=(batch_quality.accepted_rows if accepted_rows is None else accepted_rows),
        rejected_rows=rejected_rows,
        primary_source_schema_fingerprint=(
            fixture.primary.schema_fingerprint if schema_fingerprint is None else schema_fingerprint
        ),
        last_successful_event_date=last_successful_event_date,
    )


def _assert_run_is_running(connection: sqlite3.Connection, run_id: str) -> None:
    row = connection.execute(
        "SELECT status, ended_at FROM provider_runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    assert tuple(row) == ("RUNNING", None)


def _complete_reconciliation_secondary(
    connection: sqlite3.Connection,
    fixture: MarketCommitFixture,
    *,
    received_rows: int = 1,
    accepted_rows: int = 1,
    rejected_rows: int = 0,
    warning_count: int = 0,
    schema_fingerprint: str | None = None,
    ended_at: datetime | None = None,
) -> None:
    secondary = fixture.supporting[0]
    assert complete_provider_run(
        connection,
        run_id=secondary.run_id,
        ended_at=(
            datetime(2026, 9, 2, 7, 50, tzinfo=UTC)
            if ended_at is None
            else ended_at
        ),
        received_rows=received_rows,
        accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        warning_count=warning_count,
        source_schema_fingerprint=(
            secondary.schema_fingerprint
            if schema_fingerprint is None
            else schema_fingerprint
        ),
    )


def test_initial_and_child_registration_use_batch_counts_and_cumulative_version(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    parent = _build_commit(
        layout,
        run_id="run-parent",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, parent.primary)
    parent_result = _register(connection, parent)
    child = _build_commit(
        layout,
        run_id="run-child",
        sequence=1,
        new_symbols=("000001.SZ",),
        parent=parent,
    )
    _start(connection, child.primary)
    child_result = _register(connection, child)

    assert parent_result.created_version is True
    assert child_result.created_version is True
    child_run = connection.execute(
        "SELECT received_rows, accepted_rows FROM provider_runs WHERE run_id = 'run-child'"
    ).fetchone()
    child_version = connection.execute(
        "SELECT row_count, manifest_path FROM dataset_versions WHERE dataset_version = ?",
        (child.published.manifest.dataset_version,),
    ).fetchone()
    assert tuple(child_run) == (1, 1)
    assert child_version["row_count"] == 2
    assert child_version["manifest_path"] == f"silver/{child.published.ref.path}"
    watermark = connection.execute(
        "SELECT * FROM watermarks WHERE dataset = 'daily_bar'"
    ).fetchone()
    assert watermark["last_dataset_version"] == child.published.ref.sha256
    assert watermark["last_run_id"] == "run-child"


def test_daily_profile_rejects_empty_initial_provider_result(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    with pytest.raises(
        (MarketBatchIntegrityError, MarketDatasetCommitIntegrityError),
        match=r"normaliz|source batch must contain",
    ):
        _build_commit(
            _layout(tmp_path),
            run_id="run-empty",
            sequence=0,
            new_symbols=(),
        )

    assert connection.execute("SELECT COUNT(*) FROM provider_runs").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_sibling_compare_and_swap_leaves_loser_running(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    parent = _build_commit(
        layout,
        run_id="run-parent",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, parent.primary)
    _register(connection, parent)
    winner = _build_commit(
        layout,
        run_id="run-winner",
        sequence=1,
        new_symbols=("000001.SZ",),
        parent=parent,
    )
    loser = _build_commit(
        layout,
        run_id="run-loser",
        sequence=2,
        new_symbols=("300001.SZ",),
        parent=parent,
    )
    _start(connection, winner.primary)
    _start(connection, loser.primary)

    _register(connection, winner)
    with pytest.raises(DatasetRegistryConflictError, match="CAS parent"):
        _register(connection, loser)

    _assert_run_is_running(connection, "run-loser")
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 2
    assert (
        connection.execute("SELECT last_dataset_version FROM watermarks").fetchone()[0]
        == winner.published.ref.sha256
    )


def test_child_requires_registered_parent_version(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    parent = _build_commit(
        layout,
        run_id="run-parent",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    child = _build_commit(
        layout,
        run_id="run-child",
        sequence=1,
        new_symbols=("000001.SZ",),
        parent=parent,
    )
    _start(connection, child.primary)
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute(
        """
        INSERT INTO watermarks(
            dataset, last_successful_event_date, last_dataset_version,
            last_run_id, updated_at
        ) VALUES ('daily_bar', ?, ?, ?, ?)
        """,
        (
            TRADE_DATE.isoformat(),
            parent.published.ref.sha256,
            child.primary.run_id,
            "2026-09-02T09:00:00.000000Z",
        ),
    )
    connection.execute("PRAGMA foreign_keys = ON")

    with pytest.raises(DatasetRegistryConflictError, match="absent from dataset_versions"):
        _register(connection, child)

    _assert_run_is_running(connection, child.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0


def test_supporting_run_must_be_success_and_match_lineage(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    supporting = _run_meta(
        run_id="run-support",
        provider="fallback",
        started_at=datetime(2026, 9, 2, 7, 30, tzinfo=UTC),
        expected_rows=1,
    )
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-primary",
        sequence=0,
        new_symbols=("600000.SH",),
        supporting=(supporting,),
    )
    _start(connection, fixture.primary)
    _start(connection, supporting)
    with pytest.raises(DatasetRegistryConflictError, match=r"supporting.*SUCCESS"):
        _register(connection, fixture)
    _assert_run_is_running(connection, fixture.primary.run_id)

    complete_provider_run(
        connection,
        run_id=supporting.run_id,
        ended_at=datetime(2026, 9, 2, 7, 50, tzinfo=UTC),
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        source_schema_fingerprint=supporting.schema_fingerprint,
    )
    result = _register(connection, fixture)
    assert result.created_version is True


def test_supporting_run_cannot_impersonate_normalization_primary(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    supporting = _run_meta(
        run_id="run-support-impersonator",
        provider="fallback",
        started_at=datetime(2026, 9, 2, 7, 30, tzinfo=UTC),
        expected_rows=1,
    )
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-real-primary",
        sequence=0,
        new_symbols=("600000.SH",),
        supporting=(supporting,),
    )
    _start(connection, fixture.primary)
    _start(connection, supporting)
    complete_provider_run(
        connection,
        run_id=fixture.primary.run_id,
        ended_at=datetime(2026, 9, 2, 7, 59, tzinfo=UTC),
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        source_schema_fingerprint=fixture.primary.schema_fingerprint,
    )

    with pytest.raises(
        DatasetRegistryConflictError,
        match="deterministic normalization primary",
    ):
        _register(
            connection,
            fixture,
            primary_run_id=supporting.run_id,
            schema_fingerprint=supporting.schema_fingerprint,
        )

    assert connection.in_transaction is False
    _assert_run_is_running(connection, supporting.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_reconciled_v3_registers_with_independent_secondary_terminal_counts(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path))
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(connection, secondary)
    _complete_reconciliation_secondary(
        connection,
        fixture,
        received_rows=1,
        accepted_rows=0,
        rejected_rows=1,
        warning_count=7,
    )
    secondary_before = tuple(
        connection.execute(
            "SELECT * FROM provider_runs WHERE run_id = ?",
            (secondary.run_id,),
        ).fetchone()
    )

    result = _register(connection, fixture)

    assert result.created_version is True
    assert fixture.batch.reconciliation is not None
    manifest = fixture.batch.manifest
    assert isinstance(manifest, ReconciledBatchManifest)
    assert manifest.reconciliation.artifact == fixture.batch.reconciliation.reference
    secondary_after = tuple(
        connection.execute(
            "SELECT * FROM provider_runs WHERE run_id = ?",
            (secondary.run_id,),
        ).fetchone()
    )
    assert secondary_after == secondary_before
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 1


def test_reconciled_v3_accepts_exact_declared_empty_secondary_run(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path), empty_secondary=True)
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(connection, secondary)
    _complete_reconciliation_secondary(
        connection,
        fixture,
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
        warning_count=5,
    )
    secondary_before = tuple(
        connection.execute(
            "SELECT * FROM provider_runs WHERE run_id = ?",
            (secondary.run_id,),
        ).fetchone()
    )

    result = _register(connection, fixture)

    assert result.created_version is True
    assert fixture.batch.reconciliation is not None
    assert fixture.batch.reconciliation.derived.secondary_records == ()
    secondary_after = tuple(
        connection.execute(
            "SELECT * FROM provider_runs WHERE run_id = ?",
            (secondary.run_id,),
        ).fetchone()
    )
    assert secondary_after == secondary_before


@pytest.mark.parametrize(
    ("attack", "expected"),
    [
        ("request", "metadata differs"),
        ("schema", "terminal metadata differs"),
        ("received", "received_rows differs"),
        ("late_end", "ended_at cannot be later"),
    ],
)
def test_reconciled_v3_secondary_run_attacks_roll_back(
    tmp_path: Path,
    connection: sqlite3.Connection,
    attack: str,
    expected: str,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path))
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(
        connection,
        replace(secondary, request_hash="f" * 64)
        if attack == "request"
        else secondary,
    )
    _complete_reconciliation_secondary(
        connection,
        fixture,
        received_rows=0 if attack == "received" else 1,
        accepted_rows=0 if attack == "received" else 1,
        schema_fingerprint="f" * 64 if attack == "schema" else None,
        ended_at=(
            fixture.batch.manifest.created_at + timedelta(microseconds=1)
            if attack == "late_end"
            else None
        ),
    )
    before = _provider_run_rows(connection)

    with pytest.raises(DatasetRegistryConflictError, match=expected):
        _register(connection, fixture)

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize("attack", ["artifact", "secondary_bronze"])
def test_reconciled_v3_artifact_or_secondary_tamper_fails_before_sqlite(
    tmp_path: Path,
    connection: sqlite3.Connection,
    attack: str,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path))
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(connection, secondary)
    _complete_reconciliation_secondary(connection, fixture)
    published_reconciliation = fixture.batch.reconciliation
    assert published_reconciliation is not None
    if attack == "artifact":
        target = published_reconciliation.path
    else:
        target = next(
            item.payload_path
            for item in published_reconciliation.bronze_results
            if item.source_lineage.run_id == secondary.run_id
        )
    target.write_bytes(target.read_bytes() + b"tamper")
    before = _provider_run_rows(connection)

    with pytest.raises(DatasetRegistryError, match=r"complete replay|reconciliation"):
        _register(connection, fixture)

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_reconciled_v3_missing_high_level_attestation_fails_before_sqlite(
    tmp_path: Path,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path))
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(connection, secondary)
    _complete_reconciliation_secondary(connection, fixture)
    replay = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.published.ref,
        spec=DAILY_BAR_SPEC,
    )
    assert len(replay.reconciliation_attestations) == 1
    monkeypatch.setattr(
        registry_storage,
        "verify_market_dataset_replay",
        lambda *_args, **_kwargs: replace(replay, reconciliation_attestations=()),
    )
    before = _provider_run_rows(connection)

    with pytest.raises(DatasetRegistryError, match="lacks its exact high-level"):
        _register(connection, fixture)

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_reconciled_v3_normalization_owner_splice_fails_before_sqlite(
    tmp_path: Path,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path))
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(connection, secondary)
    _complete_reconciliation_secondary(connection, fixture)
    replay = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.published.ref,
        spec=DAILY_BAR_SPEC,
    )
    normalization = replay.normalization_attestations[0]
    attacked_normalization = replace(
        normalization,
        attestation=replace(
            normalization.attestation,
            primary_run_id=secondary.run_id,
        ),
    )
    monkeypatch.setattr(
        registry_storage,
        "verify_market_dataset_replay",
        lambda *_args, **_kwargs: replace(
            replay,
            normalization_attestations=(attacked_normalization,),
        ),
    )
    before = _provider_run_rows(connection)

    with pytest.raises(
        DatasetRegistryConflictError,
        match="reconciliation primary differs from deterministic normalization owner",
    ):
        _register(connection, fixture)

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("attack", "expected"),
    [
        ("accepted_hash", "hashes/status/profile differ"),
        ("context", "publication context differs"),
        ("secondary_splice", "Bronze lineages differ"),
    ],
)
def test_reconciled_v3_structural_attestation_splice_fails_before_sqlite(
    tmp_path: Path,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    attack: str,
    expected: str,
) -> None:
    fixture = _build_reconciled_commit(_layout(tmp_path))
    secondary = fixture.supporting[0]
    _start(connection, fixture.primary)
    _start(connection, secondary)
    _complete_reconciliation_secondary(connection, fixture)
    replay = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.published.ref,
        spec=DAILY_BAR_SPEC,
    )
    wrapper = replay.reconciliation_attestations[0]
    attestation = wrapper.attestation
    if attack == "accepted_hash":
        artifact = attestation.artifact.model_copy(
            update={"accepted_content_hash": "0" * 64}
        )
        attacked = replace(attestation, artifact=artifact)
    elif attack == "context":
        artifact = attestation.artifact.model_copy(update={"code_commit": "splice"})
        attacked = replace(attestation, artifact=artifact)
    else:
        attacked = replace(
            attestation,
            bronze_results=(attestation.primary_bronze, attestation.primary_bronze),
        )
    monkeypatch.setattr(
        registry_storage,
        "verify_market_dataset_replay",
        lambda *_args, **_kwargs: replace(
            replay,
            reconciliation_attestations=(replace(wrapper, attestation=attacked),),
        ),
    )
    before = _provider_run_rows(connection)

    with pytest.raises(DatasetRegistryConflictError, match=expected):
        _register(connection, fixture)

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["lineage", "counts", "schema", "request"])
def test_lineage_and_batch_metadata_failures_roll_back(
    tmp_path: Path,
    connection: sqlite3.Connection,
    failure: str,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-primary",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    if failure == "request":
        wrong = replace(fixture.primary, request_hash="f" * 64)
        _start(connection, wrong)
    else:
        _start(connection, fixture.primary)

    call: Callable[[], DatasetRegistrationResult]
    if failure == "lineage":
        unrelated = replace(
            fixture.primary,
            run_id="run-unrelated",
            request_hash="e" * 64,
        )
        _start(connection, unrelated)
        call = lambda: _register(  # noqa: E731
            connection,
            fixture,
            primary_run_id=unrelated.run_id,
        )
        expected = "exactly one trigger"
    elif failure == "counts":
        call = lambda: _register(  # noqa: E731
            connection,
            fixture,
            received_rows=2,
            accepted_rows=2,
        )
        expected = "row counts"
    elif failure == "schema":
        call = lambda: _register(  # noqa: E731
            connection,
            fixture,
            schema_fingerprint="f" * 64,
        )
        expected = "schema fingerprint"
    else:
        call = lambda: _register(connection, fixture)  # noqa: E731
        expected = "metadata differs"

    with pytest.raises(DatasetRegistryError, match=expected):
        call()

    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["path", "tamper"])
def test_path_and_replay_tamper_fail_before_sqlite_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
    failure: str,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-path",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)
    if failure == "path":
        bad_published = replace(fixture.published, path=fixture.batch.manifest_path)
    else:
        fixture.published.path.write_bytes(b"tampered")
        bad_published = fixture.published

    with pytest.raises(DatasetRegistryError):
        register_market_dataset_commit(
            connection,
            bad_published,
            data_root=fixture.layout.root,
            spec=DAILY_BAR_SPEC,
            primary_run_id=fixture.primary.run_id,
            ended_at=fixture.ended_at,
            received_rows=1,
            accepted_rows=1,
            rejected_rows=0,
            primary_source_schema_fingerprint=fixture.primary.schema_fingerprint,
            last_successful_event_date=TRADE_DATE,
        )

    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["missing", "tamper"])
def test_bronze_loss_or_tamper_fails_before_sqlite_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
    failure: str,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-bronze",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)
    bronze_payload = fixture.batch.bronze_results[0].payload_path
    if failure == "missing":
        bronze_payload.unlink()
    else:
        bronze_payload.write_bytes(bronze_payload.read_bytes() + b"tamper")

    with pytest.raises(DatasetRegistryError, match="complete replay"):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_missing_head_normalization_attestation_fails_before_sqlite_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-unattested",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)
    replay = verify_market_dataset_replay(
        fixture.layout.root,
        fixture.published.ref,
        spec=DAILY_BAR_SPEC,
    )
    assert len(replay.normalization_attestations) == 1
    unattested = replace(replay, normalization_attestations=())
    monkeypatch.setattr(
        registry_storage,
        "verify_market_dataset_replay",
        lambda *_args, **_kwargs: unattested,
    )

    with pytest.raises(DatasetRegistryError, match="lacks its exact normalization"):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_missing_head_daily_completeness_attestation_fails_before_sqlite_mutation(
    tmp_path: Path,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-daily-completeness-unattested",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)
    monkeypatch.setattr(
        registry_storage,
        "_market_trigger_batches",
        lambda *_args, **_kwargs: (SimpleNamespace(daily_completeness=object()),),
    )

    with pytest.raises(
        DatasetRegistryError,
        match="full-universe daily head trigger lacks its exact completeness attestation",
    ):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_suspension_primary_count_mismatch_is_read_only(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    run_id = "run-suspension-count-attack"
    observed_at = datetime(2026, 9, 2, 7, 2, tzinfo=UTC)
    request = DataRequest(
        dataset=DatasetName.SUSPENSION,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=(),
    )
    bronze = publish_bronze_result(
        layout=layout,
        result=ProviderResult(
            provider="tushare",
            dataset=DatasetName.SUSPENSION,
            request=request,
            request_fingerprint=request_fingerprint(request),
            observed_at=observed_at,
            source_columns=tuple(sorted(TUSHARE_SUSPENSION_COLUMNS)),
            source_header_evidence=SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION,
            rows=(),
            request_id=run_id,
            source_schema_version="tushare.suspend_d.source.v1",
        ),
    )
    report = write_quality_report(
        layout.silver,
        QualityReport(dataset=DatasetName.SUSPENSION, row_count=0),
    )
    quality = QualityEvidence(
        summary=quality_report_summary(report.report),
        report=report.ref,
        expected_rows=0,
        observed_rows=0,
        accepted_rows=0,
        rejected_rows=0,
    )
    suspension_created_at = observed_at + timedelta(minutes=2)
    proof = SimpleNamespace(
        suspension_manifest=SimpleNamespace(
            source_runs=(bronze.source_lineage,),
            quality=quality,
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
            created_at=suspension_created_at,
        ),
        suspension_normalization=SimpleNamespace(primary_run_id=run_id),
        suspension_bronze_results=(bronze,),
    )
    replayed = SimpleNamespace(attestation=proof)

    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=run_id,
            provider="tushare",
            dataset=DatasetName.SUSPENSION,
            request_hash=request_fingerprint(request),
            started_at=observed_at - timedelta(minutes=1),
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
            expected_rows=0,
        ),
    )
    assert complete_provider_run(
        connection,
        run_id=run_id,
        ended_at=observed_at + timedelta(minutes=1),
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
    )
    before = tuple(connection.execute("SELECT * FROM provider_runs").fetchone())

    with pytest.raises(DatasetRegistryConflictError, match="primary run counts differ"):
        registry_storage._validate_daily_completeness_runs(
            connection,
            daily_completeness=(replayed,),  # type: ignore[arg-type]
        )

    after = tuple(connection.execute("SELECT * FROM provider_runs").fetchone())
    assert after == before
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def _publish_suspension_bronze(
    layout: LakeLayout,
    *,
    run_id: str,
    observed_at: datetime,
    row_count: int,
) -> PublishedBronzeResult:
    request = DataRequest(
        dataset=DatasetName.SUSPENSION,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=(),
    )
    rows = tuple(
        {
            "ts_code": "600000.SH",
            "trade_date": TRADE_DATE.strftime("%Y%m%d"),
            "suspend_timing": None,
            "suspend_type": "S",
        }
        for _ in range(row_count)
    )
    return publish_bronze_result(
        layout=layout,
        result=ProviderResult(
            provider="tushare",
            dataset=DatasetName.SUSPENSION,
            request=request,
            request_fingerprint=request_fingerprint(request),
            observed_at=observed_at,
            source_columns=tuple(sorted(TUSHARE_SUSPENSION_COLUMNS)),
            source_header_evidence=(
                SourceHeaderEvidence.OBSERVED
                if rows
                else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
            ),
            rows=rows,
            request_id=run_id,
            source_schema_version="tushare.suspend_d.source.v1",
        ),
    )


def _zero_row_suspension_completeness_replay(
    layout: LakeLayout,
    *,
    primary_run_id: str,
    bronze_results: tuple[PublishedBronzeResult, ...],
    created_at: datetime,
) -> SimpleNamespace:
    report = write_quality_report(
        layout.silver,
        QualityReport(dataset=DatasetName.SUSPENSION, row_count=0),
    )
    quality = QualityEvidence(
        summary=quality_report_summary(report.report),
        report=report.ref,
        expected_rows=0,
        observed_rows=0,
        accepted_rows=0,
        rejected_rows=0,
    )
    return SimpleNamespace(
        attestation=SimpleNamespace(
            suspension_manifest=SimpleNamespace(
                source_runs=tuple(item.source_lineage for item in bronze_results),
                quality=quality,
                code_commit=CODE_COMMIT,
                config_hash=CONFIG_HASH,
                created_at=created_at,
            ),
            suspension_normalization=SimpleNamespace(primary_run_id=primary_run_id),
            suspension_bronze_results=bronze_results,
        )
    )


def _record_successful_suspension_run(
    connection: sqlite3.Connection,
    *,
    bronze: PublishedBronzeResult,
    received_rows: int,
    accepted_rows: int,
    rejected_rows: int,
    warning_count: int,
) -> None:
    observed_at = bronze.manifest.observed_at
    assert start_provider_run(
        connection,
        ProviderRunStart(
            run_id=bronze.manifest.run_id,
            provider=bronze.manifest.provider,
            dataset=DatasetName.SUSPENSION,
            request_hash=bronze.manifest.request_fingerprint,
            started_at=observed_at - timedelta(minutes=1),
            code_commit=CODE_COMMIT,
            config_hash=CONFIG_HASH,
            expected_rows=0,
        ),
    )
    assert complete_provider_run(
        connection,
        run_id=bronze.manifest.run_id,
        ended_at=observed_at + timedelta(minutes=1),
        received_rows=received_rows,
        accepted_rows=accepted_rows,
        rejected_rows=rejected_rows,
        warning_count=warning_count,
        source_schema_fingerprint=bronze.manifest.source_schema_fingerprint,
    )


def _provider_run_rows(connection: sqlite3.Connection) -> tuple[tuple[object, ...], ...]:
    return tuple(
        tuple(row)
        for row in connection.execute("SELECT * FROM provider_runs ORDER BY run_id").fetchall()
    )


def test_suspension_primary_warning_mismatch_is_read_only(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    observed_at = datetime(2026, 9, 2, 7, 2, tzinfo=UTC)
    primary = _publish_suspension_bronze(
        layout,
        run_id="run-suspension-warning-attack",
        observed_at=observed_at,
        row_count=0,
    )
    replayed = _zero_row_suspension_completeness_replay(
        layout,
        primary_run_id=primary.manifest.run_id,
        bronze_results=(primary,),
        created_at=observed_at + timedelta(minutes=2),
    )
    _record_successful_suspension_run(
        connection,
        bronze=primary,
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
        warning_count=1,
    )
    before = _provider_run_rows(connection)

    with pytest.raises(DatasetRegistryConflictError, match="primary run counts differ"):
        registry_storage._validate_daily_completeness_runs(
            connection,
            daily_completeness=(replayed,),  # type: ignore[arg-type]
        )

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_suspension_supporting_received_rows_mismatch_is_read_only(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    observed_at = datetime(2026, 9, 2, 7, 2, tzinfo=UTC)
    primary = _publish_suspension_bronze(
        layout,
        run_id="run-suspension-received-primary",
        observed_at=observed_at,
        row_count=0,
    )
    supporting = _publish_suspension_bronze(
        layout,
        run_id="run-suspension-received-supporting",
        observed_at=observed_at + timedelta(minutes=1),
        row_count=1,
    )
    replayed = _zero_row_suspension_completeness_replay(
        layout,
        primary_run_id=primary.manifest.run_id,
        bronze_results=(primary, supporting),
        created_at=observed_at + timedelta(minutes=4),
    )
    _record_successful_suspension_run(
        connection,
        bronze=primary,
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
        warning_count=0,
    )
    _record_successful_suspension_run(
        connection,
        bronze=supporting,
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
        warning_count=7,
    )
    before = _provider_run_rows(connection)

    with pytest.raises(
        DatasetRegistryConflictError,
        match="received_rows differs from exact Bronze row_count",
    ):
        registry_storage._validate_daily_completeness_runs(
            connection,
            daily_completeness=(replayed,),  # type: ignore[arg-type]
        )

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_suspension_supporting_nonreceived_counts_remain_independent(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    observed_at = datetime(2026, 9, 2, 7, 2, tzinfo=UTC)
    primary = _publish_suspension_bronze(
        layout,
        run_id="run-suspension-independent-primary",
        observed_at=observed_at,
        row_count=0,
    )
    supporting = _publish_suspension_bronze(
        layout,
        run_id="run-suspension-independent-supporting",
        observed_at=observed_at + timedelta(minutes=1),
        row_count=1,
    )
    replayed = _zero_row_suspension_completeness_replay(
        layout,
        primary_run_id=primary.manifest.run_id,
        bronze_results=(primary, supporting),
        created_at=observed_at + timedelta(minutes=4),
    )
    _record_successful_suspension_run(
        connection,
        bronze=primary,
        received_rows=0,
        accepted_rows=0,
        rejected_rows=0,
        warning_count=0,
    )
    _record_successful_suspension_run(
        connection,
        bronze=supporting,
        received_rows=1,
        accepted_rows=0,
        rejected_rows=1,
        warning_count=7,
    )
    before = _provider_run_rows(connection)

    registry_storage._validate_daily_completeness_runs(
        connection,
        daily_completeness=(replayed,),  # type: ignore[arg-type]
    )

    assert connection.in_transaction is False
    assert _provider_run_rows(connection) == before
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_dataset_version_conflict_rolls_back_run_and_watermark(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-conflict",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)
    connection.execute(
        """
        INSERT INTO dataset_versions(
            dataset_version, dataset, manifest_path, manifest_hash, created_at,
            row_count, min_event_time, max_event_time, quality_status
        ) VALUES (?, 'daily_bar', 'silver/conflict.json', ?, ?, 1, ?, ?, 'GREEN')
        """,
        (
            fixture.published.ref.sha256,
            "f" * 64,
            "2026-09-02T09:00:00.000000Z",
            "2026-08-31T16:00:00.000000Z",
            "2026-08-31T16:00:00.000000Z",
        ),
    )

    with pytest.raises(DatasetRegistryConflictError, match="immutable manifest"):
        _register(connection, fixture)

    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_success_replay_requires_exact_dataset_version_and_watermark(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-idempotent",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)
    _register(connection, fixture)
    connection.execute("UPDATE watermarks SET last_successful_event_date = '2026-09-02'")

    with pytest.raises(DatasetRegistryConflictError, match="watermark disagrees"):
        _register(connection, fixture)


def test_event_watermark_must_stay_in_batch_scope_and_never_regress(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    layout = _layout(tmp_path)
    parent = _build_commit(
        layout,
        run_id="run-parent",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, parent.primary)
    _register(connection, parent)
    child = _build_commit(
        layout,
        run_id="run-child",
        sequence=1,
        new_symbols=("000001.SZ",),
        parent=parent,
    )
    _start(connection, child.primary)

    with pytest.raises(DatasetRegistryError, match="trigger batch scope"):
        _register(
            connection,
            child,
            last_successful_event_date=TRADE_DATE + timedelta(days=1),
        )
    connection.execute("UPDATE watermarks SET last_successful_event_date = '2026-09-02'")
    with pytest.raises(DatasetRegistryConflictError, match="cannot move backward"):
        _register(connection, child)

    _assert_run_is_running(connection, child.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 1


def test_primary_completion_cannot_precede_published_commit(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-early-end",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    _start(connection, fixture.primary)

    with pytest.raises(DatasetRegistryError, match="published market commit created_at"):
        _register(
            connection,
            fixture,
            ended_at=fixture.published.manifest.created_at - timedelta(microseconds=1),
        )

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_provider_run_cannot_start_after_trigger_batch_creation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-late-start",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    late_start = replace(
        fixture.primary,
        started_at=fixture.batch.manifest.created_at + timedelta(microseconds=1),
    )
    _start(connection, late_start)

    with pytest.raises(DatasetRegistryConflictError, match="started_at cannot be later"):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_primary_run_cannot_start_after_its_exact_bronze_observation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-post-observation-start",
        sequence=0,
        new_symbols=("600000.SH",),
    )
    primary_bronze = next(
        bronze
        for bronze in fixture.batch.bronze_results
        if bronze.source_lineage.run_id == fixture.primary.run_id
    )
    impossible_start = replace(
        fixture.primary,
        started_at=primary_bronze.manifest.observed_at + timedelta(microseconds=1),
    )
    assert impossible_start.started_at < fixture.batch.manifest.created_at
    _start(connection, impossible_start)

    with pytest.raises(
        DatasetRegistryConflictError,
        match="started_at cannot be later than exact Bronze observed_at",
    ):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_supporting_run_must_finish_before_trigger_batch_creation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    supporting = _run_meta(
        run_id="run-support-late",
        provider="fallback",
        started_at=datetime(2026, 9, 2, 7, 30, tzinfo=UTC),
        expected_rows=1,
    )
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-primary",
        sequence=0,
        new_symbols=("600000.SH",),
        supporting=(supporting,),
    )
    _start(connection, fixture.primary)
    _start(connection, supporting)
    complete_provider_run(
        connection,
        run_id=supporting.run_id,
        ended_at=fixture.batch.manifest.created_at + timedelta(microseconds=1),
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        source_schema_fingerprint=supporting.schema_fingerprint,
    )

    with pytest.raises(
        DatasetRegistryConflictError,
        match="supporting provider run ended_at cannot be later",
    ):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0


def test_supporting_run_cannot_finish_before_its_exact_bronze_observation(
    tmp_path: Path,
    connection: sqlite3.Connection,
) -> None:
    supporting = _run_meta(
        run_id="run-support-pre-observation-end",
        provider="fallback",
        started_at=datetime(2026, 9, 2, 7, 30, tzinfo=UTC),
        expected_rows=1,
    )
    fixture = _build_commit(
        _layout(tmp_path),
        run_id="run-primary",
        sequence=0,
        new_symbols=("600000.SH",),
        supporting=(supporting,),
    )
    _start(connection, fixture.primary)
    _start(connection, supporting)
    complete_provider_run(
        connection,
        run_id=supporting.run_id,
        ended_at=supporting.started_at + timedelta(seconds=30),
        received_rows=1,
        accepted_rows=1,
        rejected_rows=0,
        source_schema_fingerprint=supporting.schema_fingerprint,
    )

    with pytest.raises(
        DatasetRegistryConflictError,
        match="Bronze observed_at cannot be later than supporting",
    ):
        _register(connection, fixture)

    assert connection.in_transaction is False
    _assert_run_is_running(connection, fixture.primary.run_id)
    assert connection.execute("SELECT COUNT(*) FROM dataset_versions").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM watermarks").fetchone()[0] == 0
