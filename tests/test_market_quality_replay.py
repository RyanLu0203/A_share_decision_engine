from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.expected_universe import (
    ExpectedUniverseSnapshot,
    _create_manifest_attested_snapshot,
)
from ashare_decision_engine.data.market_data import (
    DailyBarRecord,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.market_quality import validate_daily_market_completeness
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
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
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    SUSPENSION_SPEC,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_normalization import (
    ReplayedMarketNormalization,
)
from ashare_decision_engine.storage.market_quality_replay import (
    DailyMarketCompletenessIntegrityError,
    verify_daily_market_completeness_binding,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchManifest,
    BatchScope,
    DailyCompletenessEvidence,
    ManifestRef,
    PartitionKey,
    QualityEvidence,
    SourceRunLineage,
)
from ashare_decision_engine.storage.quality_artifact import (
    LoadedQualityReport,
    QualityReportArtifact,
    quality_report_reference,
    quality_report_summary,
)

TRADE_DATE = date(2026, 9, 1)
SHANGHAI = ZoneInfo("Asia/Shanghai")
DECISION_TIME = datetime(2026, 9, 1, 15, 10, tzinfo=SHANGHAI)
OBSERVED_AT = datetime(2026, 9, 1, 7, 5, tzinfo=UTC)
SUSPENSION_CREATED_AT = datetime(2026, 9, 1, 7, 15, tzinfo=UTC)
BAR_CREATED_AT = datetime(2026, 9, 1, 7, 20, tzinfo=UTC)


def _pit(*, run_id: str, provider: str = "tushare") -> PITMetadata:
    return PITMetadata(
        event_time=datetime.combine(TRADE_DATE, time(15), tzinfo=SHANGHAI),
        available_at=OBSERVED_AT,
        observed_at=OBSERVED_AT,
        ingested_at=OBSERVED_AT,
        provider=provider,
        source_record_id=f"600000.SH/{TRADE_DATE.isoformat()}",
        ingestion_run_id=run_id,
    )


def _bar() -> DailyBarRecord:
    return DailyBarRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        open=Decimal("10.00"),
        high=Decimal("10.80"),
        low=Decimal("9.90"),
        close=Decimal("10.50"),
        pre_close=Decimal("9.95"),
        volume_shares=100_000,
        amount_cny=Decimal("1040000.00"),
        pit=_pit(run_id="bar-run"),
    )


def _expected_universe(*, include_suspended_symbol: bool = False) -> ExpectedUniverseSnapshot:
    security_time = datetime(2020, 1, 1, 1, tzinfo=UTC)
    security = SecurityMasterRecord(
        symbol="600000.SH",
        provider_symbols=(ProviderSymbol(provider="fixture", symbol="600000.SH"),),
        exchange=Exchange.SSE,
        board=Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name="测试证券",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=PITMetadata(
            event_time=security_time,
            available_at=security_time,
            observed_at=security_time,
            ingested_at=security_time,
            provider="fixture",
            ingestion_run_id="security-run",
        ),
    )
    records = (security,)
    if include_suspended_symbol:
        records = (
            security,
            security.model_copy(
                update={
                    "symbol": "600001.SH",
                    "provider_symbols": (ProviderSymbol(provider="fixture", symbol="600001.SH"),),
                    "effective_name": "停牌测试证券",
                }
            ),
        )
    exchanges = (Exchange.BSE, Exchange.SSE, Exchange.SZSE)
    return _create_manifest_attested_snapshot(
        decision_time=DECISION_TIME,
        trade_date=TRADE_DATE,
        requested_exchanges=exchanges,
        covered_exchanges=(Exchange.SSE, Exchange.SZSE),
        unsupported_exchanges=(Exchange.BSE,),
        open_exchanges=(Exchange.SSE, Exchange.SZSE),
        security_master_version="1" * 64,
        calendar_version="2" * 64,
        records=records,
        security_master_manifest_sha256="3" * 64,
        calendar_manifest_sha256="4" * 64,
    )


def _lineage(dataset: DatasetName, run_id: str) -> SourceRunLineage:
    return SourceRunLineage(
        run_id=run_id,
        provider="tushare",
        request_fingerprint="5" * 64,
        source_schema_fingerprint="6" * 64,
        source_manifest=ManifestRef(
            path=(f"bronze/provider=tushare/dataset={dataset.value}/run_id={run_id}/manifest.json"),
            sha256="7" * 64,
        ),
    )


def _scope(universe_reference: ManifestRef) -> BatchScope:
    return BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=universe_reference,
        symbols=(),
        full_expected_universe=True,
    )


def _quality(
    report: QualityReport,
    *,
    accepted_rows: int,
    expected_rows: int = 1,
) -> QualityEvidence:
    artifact = QualityReportArtifact.from_quality_report(report)
    return QualityEvidence(
        summary=quality_report_summary(artifact),
        report=quality_report_reference(artifact),
        expected_rows=expected_rows,
        observed_rows=report.row_count,
        accepted_rows=accepted_rows,
        rejected_rows=report.row_count - accepted_rows,
    )


def _fixtures(
    *, with_suspended_missing: bool = False
) -> tuple[
    ExpectedUniverseSnapshot,
    pa.Table,
    pa.Table,
    QualityReportArtifact,
    BatchManifest,
    ManifestRef,
    BatchManifest,
    ManifestRef,
]:
    universe = _expected_universe(include_suspended_symbol=with_suspended_missing)
    universe_reference = ManifestRef(
        path=(f"_metadata/expected-universe/snapshots/snapshot_sha256={'8' * 64}/snapshot.json"),
        sha256="8" * 64,
    )
    scope = _scope(universe_reference)
    suspension_records = (
        (
            SuspensionRecord(
                symbol="600001.SH",
                exchange=Exchange.SSE,
                trade_date=TRADE_DATE,
                state=SuspensionState.FULL_DAY_SUSPENSION,
                suspension_reason="重大事项",
                pit=_pit(run_id="suspension-run").model_copy(
                    update={
                        "event_time": datetime.combine(
                            TRADE_DATE,
                            time(),
                            tzinfo=SHANGHAI,
                        ),
                        "source_record_id": f"600001.SH/{TRADE_DATE.isoformat()}",
                    }
                ),
            ),
        )
        if with_suspended_missing
        else ()
    )
    suspension_table = market_records_to_arrow_table(
        suspension_records,
        spec=SUSPENSION_SPEC,
    )
    suspension_report = QualityReport(
        dataset=DatasetName.SUSPENSION,
        row_count=len(suspension_records),
    )
    suspension_manifest = BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=DatasetName.SUSPENSION,
        table=SUSPENSION_SPEC.table,
        schema_version=SUSPENSION_SPEC.schema_version,
        normalizer_version=TUSHARE_SUSPENSION_PRIMARY_ALL_IN_SCOPE_V1,
        canonical_schema_fingerprint=SUSPENSION_SPEC.schema_fingerprint,
        created_at=SUSPENSION_CREATED_AT,
        source_runs=(_lineage(DatasetName.SUSPENSION, "suspension-run"),),
        parent_dataset_version=None,
        scope=scope,
        quality=_quality(
            suspension_report,
            accepted_rows=len(suspension_records),
            expected_rows=universe.universe_count,
        ),
        daily_completeness=None,
        accepted_content_hash=canonical_market_table_content_hash(
            suspension_table,
            spec=SUSPENSION_SPEC,
        ),
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    suspension_reference = ManifestRef(
        path=("_metadata/dataset=suspension/batches/run_id=suspension-run/manifest.json"),
        sha256=suspension_manifest.batch_version,
    )

    bar_table = market_records_to_arrow_table((_bar(),), spec=DAILY_BAR_SPEC)
    report = validate_daily_market_completeness(
        expected_universe=universe,
        bars=(_bar(),),
        suspensions=suspension_records,
        primary_provider="tushare",
    )
    artifact = QualityReportArtifact.from_quality_report(report)
    bar_manifest = BatchManifest(
        format_version="partitioned-batch-manifest.v2",
        dataset=DatasetName.DAILY_BAR,
        table=DAILY_BAR_SPEC.table,
        schema_version=DAILY_BAR_SPEC.schema_version,
        normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        canonical_schema_fingerprint=DAILY_BAR_SPEC.schema_fingerprint,
        created_at=BAR_CREATED_AT,
        source_runs=(_lineage(DatasetName.DAILY_BAR, "bar-run"),),
        parent_dataset_version=None,
        scope=scope,
        quality=_quality(
            report,
            accepted_rows=1,
            expected_rows=universe.universe_count,
        ),
        daily_completeness=DailyCompletenessEvidence(
            format_version="daily-completeness-evidence.v1",
            policy_version="daily-market-completeness.v1",
            suspension_batch=suspension_reference,
        ),
        accepted_content_hash=canonical_market_table_content_hash(
            bar_table,
            spec=DAILY_BAR_SPEC,
        ),
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    bar_reference = ManifestRef(
        path="_metadata/dataset=daily_bar/batches/run_id=bar-run/manifest.json",
        sha256=bar_manifest.batch_version,
    )
    return (
        universe,
        bar_table,
        suspension_table,
        artifact,
        suspension_manifest,
        suspension_reference,
        bar_manifest,
        bar_reference,
    )


def _install_replay_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    universe: ExpectedUniverseSnapshot,
    bar_table: pa.Table,
    suspension_table: pa.Table,
    suspension_manifest: BatchManifest,
) -> list[dict[str, Any]]:
    import ashare_decision_engine.storage.market_quality_replay as target

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(target, "load_expected_universe_artifact", lambda *_: universe)
    monkeypatch.setattr(
        target,
        "load_referenced_manifest",
        lambda *_args, **_kwargs: SimpleNamespace(manifest=suspension_manifest),
    )
    suspension_artifact = QualityReportArtifact.from_quality_report(
        QualityReport(dataset=DatasetName.SUSPENSION, row_count=0)
    )
    monkeypatch.setattr(
        target,
        "verify_quality_evidence",
        lambda *_: LoadedQualityReport(
            report=suspension_artifact,
            ref=quality_report_reference(suspension_artifact),
            path=Path("/verified/suspension-quality.json"),
        ),
    )

    def fake_bronze(*_args: Any, dataset: DatasetName, **_kwargs: Any) -> Any:
        return SimpleNamespace(results=(f"{dataset.value}-bronze",))

    def fake_normalization(**kwargs: Any) -> ReplayedMarketNormalization:
        calls.append(kwargs)
        spec = kwargs["spec"]
        table = bar_table if spec is DAILY_BAR_SPEC else suspension_table
        run_id = "bar-run" if spec is DAILY_BAR_SPEC else "suspension-run"
        return ReplayedMarketNormalization(
            primary_run_id=run_id,
            primary_source=cast(
                Any,
                SimpleNamespace(result=SimpleNamespace(provider="tushare")),
            ),
            table=table,
            observed_rows=table.num_rows,
            outcome="success",
            accepted_content_hash=canonical_market_table_content_hash(table, spec=spec),
        )

    monkeypatch.setattr(target, "verify_market_bronze_lineage", fake_bronze)
    monkeypatch.setattr(target, "verify_market_batch_normalization", fake_normalization)
    return calls


def test_replay_binds_bars_suspensions_universe_bronze_and_exact_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        universe,
        bar_table,
        suspension_table,
        artifact,
        suspension_manifest,
        suspension_reference,
        bar_manifest,
        bar_reference,
    ) = _fixtures()
    calls = _install_replay_fakes(
        monkeypatch,
        universe=universe,
        bar_table=bar_table,
        suspension_table=suspension_table,
        suspension_manifest=suspension_manifest,
    )

    replayed = verify_daily_market_completeness_binding(
        data_root=tmp_path,
        bar_batch_reference=bar_reference,
        bar_manifest=bar_manifest,
        bar_table=bar_table,
        declared_report=artifact,
    )

    assert replayed.suspension_batch_reference == suspension_reference
    assert replayed.suspension_manifest == suspension_manifest
    assert replayed.expected_universe == universe
    assert replayed.bar_records == (_bar(),)
    assert replayed.suspension_records == ()
    assert replayed.recomputed_report == artifact
    assert len(calls) == 2
    assert calls[0]["spec"] is DAILY_BAR_SPEC
    assert calls[0]["supplied_table"].equals(bar_table, check_metadata=True)
    assert calls[1]["spec"] is SUSPENSION_SPEC
    assert "supplied_table" not in calls[1]


def test_missing_bar_is_explained_by_exact_pit_full_day_suspension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        universe,
        bar_table,
        suspension_table,
        artifact,
        suspension_manifest,
        _,
        bar_manifest,
        bar_reference,
    ) = _fixtures(with_suspended_missing=True)
    _install_replay_fakes(
        monkeypatch,
        universe=universe,
        bar_table=bar_table,
        suspension_table=suspension_table,
        suspension_manifest=suspension_manifest,
    )

    replayed = verify_daily_market_completeness_binding(
        data_root=tmp_path,
        bar_batch_reference=bar_reference,
        bar_manifest=bar_manifest,
        bar_table=bar_table,
        declared_report=artifact,
    )

    assert replayed.recomputed_report.status is not QualityStatus.RED
    assert tuple(record.symbol for record in replayed.bar_records) == ("600000.SH",)
    assert tuple(record.symbol for record in replayed.suspension_records) == ("600001.SH",)
    assert replayed.suspension_records[0].state is SuspensionState.FULL_DAY_SUSPENSION


def test_replay_rejects_report_or_suspension_evidence_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        universe,
        bar_table,
        suspension_table,
        artifact,
        suspension_manifest,
        suspension_reference,
        bar_manifest,
        bar_reference,
    ) = _fixtures()
    _install_replay_fakes(
        monkeypatch,
        universe=universe,
        bar_table=bar_table,
        suspension_table=suspension_table,
        suspension_manifest=suspension_manifest,
    )
    wrong_report = QualityReportArtifact.from_quality_report(
        QualityReport(dataset=DatasetName.DAILY_BAR, row_count=0)
    )
    with pytest.raises(DailyMarketCompletenessIntegrityError, match="differs"):
        verify_daily_market_completeness_binding(
            data_root=tmp_path,
            bar_batch_reference=bar_reference,
            bar_manifest=bar_manifest,
            bar_table=bar_table,
            declared_report=wrong_report,
        )

    late_suspension = suspension_manifest.model_copy(
        update={"created_at": BAR_CREATED_AT.replace(minute=21)}
    )
    late_suspension_reference = suspension_reference.model_copy(
        update={"sha256": late_suspension.batch_version}
    )
    assert bar_manifest.daily_completeness is not None
    late_bar_manifest = bar_manifest.model_copy(
        update={
            "daily_completeness": bar_manifest.daily_completeness.model_copy(
                update={"suspension_batch": late_suspension_reference}
            )
        }
    )
    late_bar_reference = bar_reference.model_copy(
        update={"sha256": late_bar_manifest.batch_version}
    )
    _install_replay_fakes(
        monkeypatch,
        universe=universe,
        bar_table=bar_table,
        suspension_table=suspension_table,
        suspension_manifest=late_suspension,
    )
    with pytest.raises(DailyMarketCompletenessIntegrityError, match="later"):
        verify_daily_market_completeness_binding(
            data_root=tmp_path,
            bar_batch_reference=late_bar_reference,
            bar_manifest=late_bar_manifest,
            bar_table=bar_table,
            declared_report=artifact,
        )


def test_replay_rejects_red_suspension_quality_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        universe,
        bar_table,
        suspension_table,
        artifact,
        suspension_manifest,
        _,
        bar_manifest,
        bar_reference,
    ) = _fixtures()
    _install_replay_fakes(
        monkeypatch,
        universe=universe,
        bar_table=bar_table,
        suspension_table=suspension_table,
        suspension_manifest=suspension_manifest,
    )
    import ashare_decision_engine.storage.market_quality_replay as target

    red_artifact = QualityReportArtifact.from_quality_report(
        QualityReport(
            dataset=DatasetName.SUSPENSION,
            row_count=0,
            issues=(
                QualityIssue(
                    code="fixture.error",
                    severity=QualitySeverity.ERROR,
                    message="failure",
                    record_key=(),
                ),
            ),
        )
    )
    # The exact loader's status is the authoritative byte-level status; a tiny
    # stand-in keeps this unit focused on the composition boundary.
    monkeypatch.setattr(
        target,
        "verify_quality_evidence",
        lambda *_: SimpleNamespace(report=SimpleNamespace(status=QualityStatus.RED)),
    )
    assert red_artifact.status is QualityStatus.RED
    with pytest.raises(DailyMarketCompletenessIntegrityError, match="RED-quality"):
        verify_daily_market_completeness_binding(
            data_root=tmp_path,
            bar_batch_reference=bar_reference,
            bar_manifest=bar_manifest,
            bar_table=bar_table,
            declared_report=artifact,
        )
