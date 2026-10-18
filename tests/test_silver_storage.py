from __future__ import annotations

import socket
from datetime import UTC, date, datetime
from pathlib import Path

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
    validate_security_master_history,
)
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, load_manifest
from ashare_decision_engine.storage.silver import (
    SECURITY_MASTER_HISTORY_SPEC,
    ReferenceDatasetSpec,
    SilverStorageError,
    SilverVersionConflictError,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state" / "state.sqlite3",
    )


def _spec() -> ReferenceDatasetSpec:
    return ReferenceDatasetSpec(
        dataset=DatasetName.SECURITY_MASTER,
        table="reference_fixture",
        schema_version="reference_fixture.v1",
        normalizer_version="reference_fixture.normalizer.v1",
        arrow_schema=pa.schema(
            [
                pa.field("symbol", pa.string(), nullable=False),
                pa.field("effective_from", pa.date32(), nullable=False),
                pa.field("name", pa.string()),
            ],
            metadata={b"canonical_schema": b"reference_fixture.v1"},
        ),
        primary_key=("symbol", "effective_from"),
        date_column="effective_from",
    )


def _rows() -> list[dict[str, object]]:
    return [
        {"symbol": "600001.SH", "effective_from": date(2020, 1, 2), "name": "B"},
        {"symbol": "000001.SZ", "effective_from": date(2020, 1, 1), "name": "A"},
    ]


def _quality(row_count: int = 2) -> QualityReport:
    return QualityReport(dataset=DatasetName.SECURITY_MASTER, row_count=row_count)


def _context(*, run_id: str = "run-001", hour: int = 8) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(run_id,),
        providers=("fixture",),
        request_fingerprints=(f"request-{run_id}",),
        source_schema_fingerprints=("source-schema-v1",),
        code_commit="commit-abc",
        config_hash="config-abc",
        created_at=datetime(2026, 9, 2, hour, tzinfo=UTC),
    )


def test_publish_sorts_stages_verifies_and_replays_without_network(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    result = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=_rows(),
        quality_report=_quality(),
        context=_context(),
    )

    assert result.created
    assert result.version_directory == (
        layout.silver / "dataset=security_master" / f"version={result.manifest.dataset_version}"
    )
    assert result.parquet_path.name == "part-00000.parquet"
    assert result.manifest.min_date == date(2020, 1, 1)
    assert result.manifest.max_date == date(2020, 1, 2)
    assert result.manifest.row_count == 2
    assert (
        load_manifest(
            result.manifest_path,
            expected_sha256=result.manifest_sha256,
        ).manifest
        == result.manifest
    )

    original_create_connection = socket.create_connection
    socket.create_connection = lambda *_args, **_kwargs: (_ for _ in ()).throw(  # type: ignore[assignment]
        AssertionError("network access is forbidden during manifest replay")
    )
    try:
        table = load_reference_dataset(
            result.manifest_path,
            _spec(),
            expected_manifest_sha256=result.manifest_sha256,
        )
    finally:
        socket.create_connection = original_create_connection

    assert table.column("symbol").to_pylist() == ["000001.SZ", "600001.SH"]
    assert not tuple(tmp_path.rglob("*.duckdb"))
    assert not tuple(layout.staging.iterdir())


def test_same_content_in_different_order_is_an_idempotent_no_op(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    first = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=_rows(),
        quality_report=_quality(),
        context=_context(),
    )
    second = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=reversed(_rows()),
        quality_report=_quality(),
        context=_context(run_id="run-002", hour=9),
    )

    assert not second.created
    assert second.version_directory == first.version_directory
    assert second.manifest_sha256 == first.manifest_sha256
    assert second.manifest.run_ids == ("run-001",)
    assert len(tuple((layout.silver / "dataset=security_master").iterdir())) == 1


def test_same_rows_with_different_quality_evidence_create_distinct_versions(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    green = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=_rows(),
        quality_report=_quality(),
        context=_context(),
    )
    amber_report = QualityReport(
        dataset=DatasetName.SECURITY_MASTER,
        row_count=2,
        issues=(
            QualityIssue(
                code="fixture.fallback_unavailable",
                severity=QualitySeverity.WARNING,
                message="synthetic fallback was unavailable",
            ),
        ),
    )
    amber = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=reversed(_rows()),
        quality_report=amber_report,
        context=_context(run_id="run-002", hour=9),
    )

    assert green.manifest.dataset_version != amber.manifest.dataset_version
    assert amber.created
    assert amber.manifest.quality.status.value == "amber"
    assert len(tuple((layout.silver / "dataset=security_master").iterdir())) == 2


@pytest.mark.parametrize("case", ["empty", "missing_pk", "duplicate", "extra"])
def test_invalid_canonical_rows_never_reach_silver(tmp_path: Path, case: str) -> None:
    rows = _rows()
    quality = _quality()
    if case == "empty":
        rows = []
        quality = _quality(0)
    elif case == "missing_pk":
        rows[0].pop("symbol")
    elif case == "duplicate":
        rows[1] = dict(rows[0])
    else:
        rows[0]["provider_native_name"] = "must not escape adapter"

    layout = _layout(tmp_path)
    with pytest.raises(SilverStorageError):
        publish_reference_dataset(
            layout=layout,
            spec=_spec(),
            rows=rows,
            quality_report=quality,
            context=_context(),
        )

    dataset_root = layout.silver / "dataset=security_master"
    assert not dataset_root.exists() or not tuple(dataset_root.glob("version=*"))


def test_red_quality_is_rejected_before_staging(tmp_path: Path) -> None:
    report = QualityReport(
        dataset=DatasetName.SECURITY_MASTER,
        row_count=2,
        issues=(
            QualityIssue(
                code="fixture.hard_failure",
                severity=QualitySeverity.ERROR,
                message="synthetic hard failure",
            ),
        ),
    )
    layout = _layout(tmp_path)

    with pytest.raises(SilverStorageError, match="RED"):
        publish_reference_dataset(
            layout=layout,
            spec=_spec(),
            rows=_rows(),
            quality_report=report,
            context=_context(),
        )

    assert not layout.root.exists()


def test_publish_rejects_symlinked_dataset_directory(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    outside = tmp_path / "outside"
    outside.mkdir()
    (layout.silver / "dataset=security_master").symlink_to(
        outside,
        target_is_directory=True,
    )

    with pytest.raises(SilverStorageError, match="symbolic link"):
        publish_reference_dataset(
            layout=layout,
            spec=_spec(),
            rows=_rows(),
            quality_report=_quality(),
            context=_context(),
        )

    assert not tuple(outside.iterdir())


def test_post_write_failure_leaves_no_published_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)

    def fail_verification(_path: Path, _spec: ReferenceDatasetSpec, _rows: int) -> None:
        raise SilverStorageError("injected post-write verification failure")

    monkeypatch.setattr(silver, "_verify_parquet", fail_verification)
    with pytest.raises(SilverStorageError, match="injected"):
        publish_reference_dataset(
            layout=layout,
            spec=_spec(),
            rows=_rows(),
            quality_report=_quality(),
            context=_context(),
        )

    dataset_root = layout.silver / "dataset=security_master"
    assert not tuple(dataset_root.glob("version=*"))
    assert not tuple(layout.staging.iterdir())


def test_parquet_tampering_blocks_load_and_idempotent_republish(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    result = publish_reference_dataset(
        layout=layout,
        spec=_spec(),
        rows=_rows(),
        quality_report=_quality(),
        context=_context(),
    )
    result.parquet_path.write_bytes(result.parquet_path.read_bytes() + b"tampered")

    with pytest.raises(ManifestIntegrityError, match=r"size mismatch|checksum mismatch"):
        load_reference_dataset(result.manifest_path, _spec())
    with pytest.raises(SilverVersionConflictError, match="failed verification"):
        publish_reference_dataset(
            layout=layout,
            spec=_spec(),
            rows=_rows(),
            quality_report=_quality(),
            context=_context(run_id="run-002"),
        )


def test_real_security_master_schema_accepts_only_canonical_model_mapping(
    tmp_path: Path,
) -> None:
    timestamp = datetime(2020, 1, 1, tzinfo=UTC)
    record = SecurityMasterRecord(
        symbol="600000.SH",
        provider_symbols=(ProviderSymbol(provider="fixture", symbol="600000.SH"),),
        exchange=Exchange.SSE,
        board=Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name="浦发银行",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=PITMetadata(
            event_time=timestamp,
            available_at=timestamp,
            observed_at=timestamp,
            ingested_at=timestamp,
            provider="fixture",
            ingestion_run_id="run-real",
        ),
    )
    report = validate_security_master_history((record,))
    result = publish_reference_dataset(
        layout=_layout(tmp_path),
        spec=SECURITY_MASTER_HISTORY_SPEC,
        rows=(record.model_dump(mode="python"),),
        quality_report=report,
        context=_context(run_id="run-real"),
    )

    replay = load_reference_dataset(result.manifest_path, SECURITY_MASTER_HISTORY_SPEC)
    assert replay.schema.equals(
        SECURITY_MASTER_HISTORY_SPEC.arrow_schema,
        check_metadata=True,
    )
    assert replay.column("symbol").to_pylist() == ["600000.SH"]


def test_context_and_spec_reject_ambiguous_contracts() -> None:
    context = SilverWriteContext(
        run_ids=("run-b", "run-a", "run-a"),
        providers=("tushare", "baostock", "tushare"),
        request_fingerprints=("request-b", "request-a"),
        source_schema_fingerprints=("schema-b", "schema-a"),
        code_commit="code",
        config_hash="config",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    assert context.run_ids == ("run-a", "run-b")
    assert context.providers == ("baostock", "tushare")

    with pytest.raises(ValueError, match="timezone-aware"):
        SilverWriteContext(
            run_ids=("run",),
            providers=("fixture",),
            request_fingerprints=("request",),
            source_schema_fingerprints=("schema",),
            code_commit="code",
            config_hash="config",
            created_at=datetime(2026, 9, 2),
        )
    with pytest.raises(ValueError, match="date_column"):
        ReferenceDatasetSpec(
            dataset=DatasetName.SECURITY_MASTER,
            table="invalid",
            schema_version="v1",
            normalizer_version="v1",
            arrow_schema=pa.schema([pa.field("symbol", pa.string())]),
            primary_key=("symbol",),
            date_column="missing",
        )
