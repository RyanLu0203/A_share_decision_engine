from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.industry_membership import (
    INDUSTRY_MEMBERSHIP_EVIDENCE_KIND,
    IndustryMembershipRecord,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    ManifestIntegrityError,
    canonical_manifest_bytes,
    sha256_file,
)
from ashare_decision_engine.storage.reference import (
    load_industry_membership_history,
    publish_industry_membership_history,
)
from ashare_decision_engine.storage.silver import (
    INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    PublishedSilverDataset,
    SilverStorageError,
    SilverWriteContext,
    publish_reference_dataset,
)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _context(*, run_id: str = "run-membership-001", hour: int = 8) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=("run-membership-001", run_id),
        providers=("licensed_fixture",),
        request_fingerprints=(f"request-{run_id}",),
        source_schema_fingerprints=("fixture-industry-membership-source.v1",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=datetime(2026, 9, 2, hour, tzinfo=UTC),
    )


def _pit(
    effective_from: date,
    *,
    provider: str = "licensed_fixture",
    missing_available_at: bool = False,
    source_record_id: str | None = "membership-source-1",
    revision_id: str | None = "revision-1",
    ingestion_run_id: str = "run-membership-001",
) -> PITMetadata:
    event_time = datetime.combine(
        effective_from - timedelta(days=1),
        time(16),
        tzinfo=UTC,
    )
    resolved_available_at = None if missing_available_at else event_time + timedelta(hours=1)
    observed_at = (resolved_available_at or event_time) + timedelta(hours=1)
    return PITMetadata(
        event_time=event_time,
        available_at=resolved_available_at,
        observed_at=observed_at,
        ingested_at=observed_at + timedelta(minutes=1),
        provider=provider,
        source_record_id=source_record_id,
        source_updated_at=event_time + timedelta(minutes=30),
        revision_id=revision_id,
        ingestion_run_id=ingestion_run_id,
    )


def _record(**overrides: Any) -> IndustryMembershipRecord:
    effective_from = cast(date, overrides.get("effective_from", date(2024, 1, 1)))
    pit = cast(PITMetadata, overrides.pop("pit", _pit(effective_from)))
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "taxonomy": "CITIC",
        "taxonomy_version": "2024",
        "level": 1,
        "industry_code": "10",
        "industry_name": "银行",
        "effective_from": effective_from,
        "effective_to": None,
        "published_at": pit.available_at - timedelta(minutes=15)
        if pit.available_at is not None
        else pit.event_time,
        "source_document_reference": "licensed://citic/2024/600000",
        "evidence_kind": INDUSTRY_MEMBERSHIP_EVIDENCE_KIND,
        "pit": pit,
    }
    values.update(overrides)
    return IndustryMembershipRecord(**values)


def _forged_rows(case: str) -> tuple[dict[str, Any], ...]:
    if case == "wrong-evidence-kind":
        row = _record().model_dump(mode="python")
        row["evidence_kind"] = "current_snapshot"
        return (row,)
    if case == "missing-availability":
        records = (_record(pit=_pit(date(2024, 1, 1), missing_available_at=True)),)
    elif case == "missing-source-record-id":
        records = (_record(pit=_pit(date(2024, 1, 1), source_record_id=None)),)
    elif case == "missing-revision-id":
        records = (_record(pit=_pit(date(2024, 1, 1), revision_id=None)),)
    elif case == "overlapping-interval":
        records = (
            _record(effective_to=date(2024, 7, 1)),
            _record(
                effective_from=date(2024, 6, 1),
                pit=_pit(
                    date(2024, 6, 1),
                    source_record_id="membership-source-overlap",
                    revision_id="revision-overlap",
                ),
            ),
        )
    elif case == "mixed-primary-provider":
        records = (
            _record(),
            _record(
                symbol="000001.SZ",
                source_document_reference="licensed://other/2024/000001",
                pit=_pit(
                    date(2024, 1, 1),
                    provider="other_fixture",
                    source_record_id="other-membership-source",
                    revision_id="other-revision",
                ),
            ),
        )
    else:  # pragma: no cover - the test parameter list owns this closed set
        raise AssertionError(f"unsupported forged-row case: {case}")
    return tuple(record.model_dump(mode="python") for record in records)


def _expected_schema() -> pa.Schema:
    pit_type = pa.struct(
        [
            pa.field("event_time", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("available_at", pa.timestamp("us", tz="UTC")),
            pa.field("observed_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("ingested_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("provider", pa.string(), nullable=False),
            pa.field("source_record_id", pa.string()),
            pa.field("source_updated_at", pa.timestamp("us", tz="UTC")),
            pa.field("revision_id", pa.string()),
            pa.field("ingestion_run_id", pa.string(), nullable=False),
        ]
    )
    return pa.schema(
        [
            pa.field("schema_version", pa.string(), nullable=False),
            pa.field("symbol", pa.string(), nullable=False),
            pa.field("taxonomy", pa.string(), nullable=False),
            pa.field("taxonomy_version", pa.string(), nullable=False),
            pa.field("level", pa.int64(), nullable=False),
            pa.field("industry_code", pa.string(), nullable=False),
            pa.field("industry_name", pa.string(), nullable=False),
            pa.field("effective_from", pa.date32(), nullable=False),
            pa.field("effective_to", pa.date32()),
            pa.field("published_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("evidence_kind", pa.string(), nullable=False),
            pa.field("pit", pit_type, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"industry_membership_history.v1",
            b"effective_interval": b"[effective_from,effective_to)",
            b"current_snapshot_backfill": b"forbidden",
        },
    )


def _forge_signed_membership_artifact(
    published: PublishedSilverDataset,
    *,
    case: str,
) -> None:
    rows = pq.ParquetFile(published.parquet_path).read().to_pylist()
    if case == "wrong-evidence-kind":
        rows[0]["evidence_kind"] = "current_snapshot"
    elif case == "missing-source-record-id":
        pit = dict(cast(dict[str, object], rows[0]["pit"]))
        pit["source_record_id"] = None
        rows[0]["pit"] = pit
    else:  # pragma: no cover - the test parameter list owns this closed set
        raise AssertionError(f"unsupported signed-artifact case: {case}")

    table = pa.Table.from_pylist(
        rows,
        schema=INDUSTRY_MEMBERSHIP_HISTORY_SPEC.arrow_schema,
    )
    pq.write_table(table, published.parquet_path)
    forged_file = published.manifest.files[0].model_copy(
        update={
            "size_bytes": published.parquet_path.stat().st_size,
            "sha256": sha256_file(published.parquet_path),
        }
    )
    forged_manifest = published.manifest.model_copy(
        update={
            "dataset_version": silver._dataset_version(
                table,
                INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
                published.manifest.quality,
            ),
            "files": (forged_file,),
        }
    )
    published.manifest_path.write_bytes(canonical_manifest_bytes(forged_manifest))


def test_industry_membership_spec_is_exact_and_versioned() -> None:
    spec = INDUSTRY_MEMBERSHIP_HISTORY_SPEC

    assert spec.arrow_schema.equals(_expected_schema(), check_metadata=True)
    assert spec.primary_key == (
        "symbol",
        "taxonomy",
        "taxonomy_version",
        "level",
        "effective_from",
    )
    assert spec.table == "industry_membership_history"
    assert spec.schema_version == "industry_membership_history.v1"
    assert spec.date_column == "effective_from"


def test_typed_publish_is_sorted_manifest_pinned_and_permutation_idempotent(
    tmp_path: Path,
) -> None:
    version_2024 = _record()
    version_2025 = _record(
        taxonomy_version="2025",
        industry_code="11",
        industry_name="银行 II",
        source_document_reference="licensed://citic/2025/600000",
        pit=_pit(
            date(2024, 1, 1),
            source_record_id="membership-source-2025",
            revision_id="revision-2025",
        ),
    )
    szse = _record(
        symbol="000001.SZ",
        industry_code="20",
        industry_name="非银金融",
        source_document_reference="licensed://citic/2024/000001",
        pit=_pit(
            date(2024, 1, 1),
            source_record_id="membership-source-szse",
            revision_id="revision-szse",
        ),
    )
    layout = _layout(tmp_path)

    first = publish_industry_membership_history(
        layout=layout,
        records=(version_2025, version_2024, szse),
        context=_context(),
    )
    second = publish_industry_membership_history(
        layout=layout,
        records=(szse, version_2024, version_2025),
        context=_context(run_id="run-membership-002", hour=9),
    )
    replayed = load_industry_membership_history(
        first.manifest_path,
        expected_manifest_sha256=first.manifest_sha256,
    )

    assert replayed == (szse, version_2024, version_2025)
    assert first.created is True
    assert second.created is False
    assert second.version_directory == first.version_directory
    assert second.manifest.dataset_version == first.manifest.dataset_version
    assert second.manifest_sha256 == first.manifest_sha256
    assert first.manifest.primary_key == INDUSTRY_MEMBERSHIP_HISTORY_SPEC.primary_key
    assert first.manifest.canonical_schema_fingerprint == (
        INDUSTRY_MEMBERSHIP_HISTORY_SPEC.schema_fingerprint
    )
    assert first.manifest.row_count == 3
    assert first.manifest.min_date == first.manifest.max_date == date(2024, 1, 1)
    assert first.manifest.dataset.value == "industry_membership"
    assert (
        pq.ParquetFile(first.parquet_path)
        .read()
        .schema.equals(
            _expected_schema(),
            check_metadata=True,
        )
    )
    assert len(tuple((layout.silver / "dataset=industry_membership").glob("version=*"))) == 1


@pytest.mark.parametrize(
    "records",
    [
        pytest.param(
            lambda: (_record(pit=_pit(date(2024, 1, 1), missing_available_at=True)),),
            id="missing-availability",
        ),
        pytest.param(
            lambda: (_record(pit=_pit(date(2024, 1, 1), source_record_id=None)),),
            id="missing-source-record-id",
        ),
        pytest.param(
            lambda: (_record(pit=_pit(date(2024, 1, 1), revision_id=None)),),
            id="missing-revision-id",
        ),
        pytest.param(
            lambda: (
                _record(effective_to=date(2024, 7, 1)),
                _record(
                    effective_from=date(2024, 6, 1),
                    pit=_pit(
                        date(2024, 6, 1),
                        source_record_id="membership-source-overlap",
                        revision_id="revision-overlap",
                    ),
                ),
            ),
            id="overlapping-interval",
        ),
        pytest.param(
            lambda: (
                _record(),
                _record(
                    symbol="000001.SZ",
                    source_document_reference="licensed://other/2024/000001",
                    pit=_pit(
                        date(2024, 1, 1),
                        provider="other_fixture",
                        source_record_id="other-membership-source",
                        revision_id="other-revision",
                    ),
                ),
            ),
            id="mixed-primary-provider",
        ),
    ],
)
def test_red_membership_history_never_publishes(
    tmp_path: Path,
    records: Any,
) -> None:
    layout = _layout(tmp_path)

    with pytest.raises(SilverStorageError, match="RED"):
        publish_industry_membership_history(
            layout=layout,
            records=records(),
            context=_context(),
        )

    assert not layout.root.exists()


def test_manifest_hash_parquet_tamper_and_schema_drift_fail_replay(tmp_path: Path) -> None:
    wrong_hash = publish_industry_membership_history(
        layout=_layout(tmp_path / "wrong-hash"),
        records=(_record(),),
        context=_context(),
    )
    with pytest.raises(ManifestIntegrityError, match=r"checksum|SHA-256"):
        load_industry_membership_history(
            wrong_hash.manifest_path,
            expected_manifest_sha256="0" * 64,
        )

    parquet_tamper = publish_industry_membership_history(
        layout=_layout(tmp_path / "parquet-tamper"),
        records=(_record(),),
        context=_context(run_id="run-parquet-tamper"),
    )
    parquet_tamper.parquet_path.write_bytes(parquet_tamper.parquet_path.read_bytes() + b"tamper")
    with pytest.raises(ManifestIntegrityError, match=r"size mismatch|checksum mismatch"):
        load_industry_membership_history(parquet_tamper.manifest_path)

    schema_drift = publish_industry_membership_history(
        layout=_layout(tmp_path / "schema-drift"),
        records=(_record(),),
        context=_context(run_id="run-schema-drift"),
    )
    table = pq.ParquetFile(schema_drift.parquet_path).read()
    drifted_metadata = dict(table.schema.metadata or {})
    drifted_metadata[b"unexpected_schema_revision"] = b"v2"
    pq.write_table(table.replace_schema_metadata(drifted_metadata), schema_drift.parquet_path)
    drifted_file = schema_drift.manifest.files[0].model_copy(
        update={
            "size_bytes": schema_drift.parquet_path.stat().st_size,
            "sha256": sha256_file(schema_drift.parquet_path),
        }
    )
    drifted_manifest = schema_drift.manifest.model_copy(update={"files": (drifted_file,)})
    schema_drift.manifest_path.write_bytes(canonical_manifest_bytes(drifted_manifest))

    with pytest.raises(SilverStorageError, match="schema"):
        load_industry_membership_history(schema_drift.manifest_path)


@pytest.mark.parametrize(
    "case",
    [
        "wrong-evidence-kind",
        "missing-availability",
        "missing-source-record-id",
        "missing-revision-id",
        "overlapping-interval",
        "mixed-primary-provider",
    ],
)
def test_generic_publisher_revalidates_membership_domain_before_any_write(
    tmp_path: Path,
    case: str,
) -> None:
    rows = _forged_rows(case)
    layout = _layout(tmp_path)

    with pytest.raises(SilverStorageError):
        publish_reference_dataset(
            layout=layout,
            spec=INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
            rows=rows,
            quality_report=QualityReport(
                dataset=DatasetName.INDUSTRY_MEMBERSHIP,
                row_count=len(rows),
            ),
            context=_context(run_id=f"run-forged-{case}"),
        )

    assert not layout.root.exists()


def test_generic_publisher_rejects_forged_membership_quality_report(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    forged_report = QualityReport(
        dataset=DatasetName.INDUSTRY_MEMBERSHIP,
        row_count=1,
        issues=(
            QualityIssue(
                code="forged.warning",
                severity=QualitySeverity.WARNING,
                message="caller-supplied evidence not produced by the domain validator",
            ),
        ),
    )

    with pytest.raises(SilverStorageError, match="does not exactly match"):
        publish_reference_dataset(
            layout=layout,
            spec=INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
            rows=(_record().model_dump(mode="python"),),
            quality_report=forged_report,
            context=_context(),
        )

    assert not layout.root.exists()


def test_generic_publisher_rejects_noncanonical_membership_text_before_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    row = _record().model_dump(mode="python")
    row["symbol"] = " 600000.SH "

    with pytest.raises(SilverStorageError, match="canonical domain values"):
        publish_reference_dataset(
            layout=layout,
            spec=INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
            rows=(row,),
            quality_report=QualityReport(
                dataset=DatasetName.INDUSTRY_MEMBERSHIP,
                row_count=1,
            ),
            context=_context(),
        )

    assert not layout.root.exists()


def test_generic_publisher_rejects_shadow_membership_spec_before_any_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    shadow_spec = replace(INDUSTRY_MEMBERSHIP_HISTORY_SPEC)

    with pytest.raises(SilverStorageError, match="INDUSTRY_MEMBERSHIP_HISTORY_SPEC"):
        publish_reference_dataset(
            layout=layout,
            spec=shadow_spec,
            rows=(_record().model_dump(mode="python"),),
            quality_report=QualityReport(
                dataset=DatasetName.INDUSTRY_MEMBERSHIP,
                row_count=1,
            ),
            context=_context(),
        )

    assert not layout.root.exists()


@pytest.mark.parametrize("case", ["provider-mismatch", "run-id-omission"])
def test_typed_publisher_binds_membership_rows_to_declared_lineage(
    tmp_path: Path,
    case: str,
) -> None:
    layout = _layout(tmp_path)
    if case == "provider-mismatch":
        records = (
            _record(
                pit=_pit(
                    date(2024, 1, 1),
                    provider="other_fixture",
                )
            ),
        )
        context = _context()
        expected_error = "providers"
    else:
        records = (
            _record(
                pit=_pit(
                    date(2024, 1, 1),
                    ingestion_run_id="undeclared-run",
                )
            ),
        )
        context = _context()
        expected_error = "ingestion_run_id"

    with pytest.raises(SilverStorageError, match=expected_error):
        publish_industry_membership_history(
            layout=layout,
            records=records,
            context=context,
        )

    assert not layout.root.exists()


@pytest.mark.parametrize(
    "case",
    ["wrong-evidence-kind", "missing-source-record-id"],
)
def test_typed_loader_revalidates_signed_membership_artifact(
    tmp_path: Path,
    case: str,
) -> None:
    published = publish_industry_membership_history(
        layout=_layout(tmp_path),
        records=(_record(),),
        context=_context(),
    )
    _forge_signed_membership_artifact(published, case=case)

    with pytest.raises(SilverStorageError):
        load_industry_membership_history(published.manifest_path)
