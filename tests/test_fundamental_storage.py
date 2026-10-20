from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.fundamentals import (
    FUNDAMENTAL_FACT_EVIDENCE_KIND,
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalUnit,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
    validate_fundamental_fact_history,
)
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
    QualityStatus,
)
from ashare_decision_engine.storage import silver
from ashare_decision_engine.storage.fundamentals import (
    load_fundamental_fact_history,
    publish_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    ManifestIntegrityError,
    canonical_manifest_bytes,
    sha256_file,
)
from ashare_decision_engine.storage.silver import (
    FUNDAMENTAL_FACT_PIT_SPEC,
    PublishedSilverDataset,
    SilverStorageError,
    SilverWriteContext,
    publish_reference_dataset,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PROVIDER = "licensed_fundamentals"
_RUN_ID = "run-fundamentals-001"
_PUBLISHED_AT = datetime(2024, 3, 29, 7, tzinfo=UTC)
_AVAILABLE_AT = datetime(2024, 3, 29, 8, tzinfo=UTC)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _context(
    *,
    run_id: str = _RUN_ID,
    providers: tuple[str, ...] = (_PROVIDER,),
    created_at: datetime = datetime(2026, 9, 4, 8, tzinfo=UTC),
) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(_RUN_ID, run_id),
        providers=providers,
        request_fingerprints=(f"request-{run_id}",),
        source_schema_fingerprints=("fixture-fundamental-source.v1",),
        code_commit="commit-fundamental-fixture",
        config_hash="config-fundamental-fixture",
        created_at=created_at,
    )


def _pit(
    *,
    period_end: date = date(2023, 12, 31),
    published_at: datetime = _PUBLISHED_AT,
    available_at: datetime | None = _AVAILABLE_AT,
    observed_at: datetime | None = None,
    ingested_at: datetime | None = None,
    provider: str = _PROVIDER,
    source_record_id: str | None = "filing-r0-revenue",
    source_updated_at: datetime | None = _PUBLISHED_AT,
    revision_id: str | None = "revision-0",
    ingestion_run_id: str = _RUN_ID,
) -> PITMetadata:
    resolved_observed_at = observed_at or (
        available_at or published_at + timedelta(hours=1)
    )
    resolved_ingested_at = ingested_at or resolved_observed_at + timedelta(minutes=1)
    return PITMetadata(
        event_time=datetime.combine(period_end, time(15), tzinfo=_SHANGHAI),
        available_at=available_at,
        observed_at=resolved_observed_at,
        ingested_at=resolved_ingested_at,
        provider=provider,
        source_record_id=source_record_id,
        source_updated_at=source_updated_at,
        revision_id=revision_id,
        ingestion_run_id=ingestion_run_id,
    )


def _fact(
    *,
    symbol: str = "600000.SH",
    statement_type: StatementType = StatementType.INCOME_STATEMENT,
    consolidation_scope: ConsolidationScope = ConsolidationScope.CONSOLIDATED,
    filing_type: FilingType = FilingType.FY,
    period_basis: PeriodBasis = PeriodBasis.YEAR_TO_DATE,
    period_start: date = date(2023, 1, 1),
    period_end: date = date(2023, 12, 31),
    metric: str = "revenue",
    value: Decimal = Decimal("1000000000.25"),
    unit: FundamentalUnit = FundamentalUnit.CURRENCY,
    currency: Literal["CNY"] | None = "CNY",
    source_company_type: str = "1",
    revision_id: str = "revision-0",
    revision_sequence: int = 0,
    revision_status: RevisionStatus = RevisionStatus.ORIGINAL,
    published_at: datetime = _PUBLISHED_AT,
    publication_time_basis: PublicationTimeBasis = (
        PublicationTimeBasis.SOURCE_TIMESTAMP
    ),
    source_document_reference: str = "licensed://filing/600000/2023/fy/r0",
    pit: PITMetadata | None = None,
) -> FundamentalFactRecord:
    resolved_pit = pit or _pit(
        period_end=period_end,
        published_at=published_at,
        source_record_id=f"filing-{revision_id}-{metric}",
        source_updated_at=published_at,
        revision_id=revision_id,
    )
    return FundamentalFactRecord(
        symbol=symbol,
        statement_type=statement_type,
        consolidation_scope=consolidation_scope,
        filing_type=filing_type,
        period_basis=period_basis,
        period_start=period_start,
        period_end=period_end,
        metric=metric,
        value=value,
        unit=unit,
        currency=currency,
        source_company_type=source_company_type,
        revision_id=revision_id,
        revision_sequence=revision_sequence,
        revision_status=revision_status,
        published_at=published_at,
        publication_time_basis=publication_time_basis,
        source_document_reference=source_document_reference,
        evidence_kind=FUNDAMENTAL_FACT_EVIDENCE_KIND,
        pit=resolved_pit,
    )


def _revision(
    sequence: int,
    *,
    published_at: datetime,
    available_at: datetime,
    metrics: tuple[str, ...] = ("net_profit", "revenue"),
    provider: str = _PROVIDER,
    ingestion_run_id: str = _RUN_ID,
    source_document_reference: str | None = None,
) -> tuple[FundamentalFactRecord, ...]:
    revision_id = f"revision-{sequence}"
    status = RevisionStatus.ORIGINAL if sequence == 0 else RevisionStatus.RESTATED
    document = source_document_reference or (
        f"licensed://filing/600000/2023/fy/r{sequence}"
    )
    return tuple(
        _fact(
            metric=metric,
            value=Decimal("100") + Decimal(sequence),
            revision_id=revision_id,
            revision_sequence=sequence,
            revision_status=status,
            published_at=published_at,
            source_document_reference=document,
            pit=_pit(
                published_at=published_at,
                available_at=available_at,
                observed_at=available_at + timedelta(minutes=1),
                ingested_at=available_at + timedelta(minutes=2),
                provider=provider,
                source_record_id=f"filing-r{sequence}-{metric}",
                source_updated_at=published_at,
                revision_id=revision_id,
                ingestion_run_id=ingestion_run_id,
            ),
        )
        for metric in metrics
    )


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
            pa.field("statement_type", pa.string(), nullable=False),
            pa.field("consolidation_scope", pa.string(), nullable=False),
            pa.field("filing_type", pa.string(), nullable=False),
            pa.field("period_basis", pa.string(), nullable=False),
            pa.field("period_start", pa.date32(), nullable=False),
            pa.field("period_end", pa.date32(), nullable=False),
            pa.field("metric", pa.string(), nullable=False),
            pa.field("value", pa.decimal128(38, 12), nullable=False),
            pa.field("unit", pa.string(), nullable=False),
            pa.field("currency", pa.string()),
            pa.field("source_company_type", pa.string(), nullable=False),
            pa.field("revision_id", pa.string(), nullable=False),
            pa.field("revision_sequence", pa.int32(), nullable=False),
            pa.field("revision_status", pa.string(), nullable=False),
            pa.field("published_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("publication_time_basis", pa.string(), nullable=False),
            pa.field("source_document_reference", pa.string(), nullable=False),
            pa.field("evidence_kind", pa.string(), nullable=False),
            pa.field("pit", pit_type, nullable=False),
        ],
        metadata={
            b"canonical_schema": b"fundamental_fact_pit.v1",
            b"revision_semantics": b"atomic_full_statement_snapshot",
            b"point_in_time_cutoff": b"published_at_and_available_at",
            b"metric_completeness": b"requires_external_versioned_dictionary",
            b"source_company_type": b"provider_normalized_opaque_code",
            b"decimal_policy": b"reject_out_of_scale_or_range",
        },
    )


def _record_sort_key(record: FundamentalFactRecord) -> tuple[object, ...]:
    return (
        record.symbol,
        record.statement_type.value,
        record.consolidation_scope.value,
        record.filing_type.value,
        record.period_basis.value,
        record.period_start,
        record.period_end,
        record.metric,
        record.revision_id,
    )


def _forged_rows(case: str) -> tuple[dict[str, Any], ...]:
    if case == "wrong-evidence-kind":
        row = _fact().model_dump(mode="python")
        row["evidence_kind"] = "single_metric_observation"
        return (row,)
    records: tuple[FundamentalFactRecord, ...]
    if case == "missing-availability":
        records = (
            _fact(
                pit=_pit(
                    available_at=None,
                    source_updated_at=None,
                )
            ),
        )
    elif case == "missing-source-record-id":
        records = (_fact(pit=_pit(source_record_id=None)),)
    elif case == "missing-revision-id":
        row = _fact().model_dump(mode="python")
        pit = dict(cast(dict[str, object], row["pit"]))
        pit["revision_id"] = None
        row["pit"] = pit
        return (row,)
    elif case == "revision-gap":
        records = _revision(
            2,
            published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
            available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
        )
    elif case == "inconsistent-bundle":
        records = (
            _fact(),
            _fact(
                metric="net_profit",
                source_document_reference="licensed://different-document",
            ),
        )
    elif case == "inconsistent-company-type":
        records = (
            _fact(),
            _fact(metric="net_profit", source_company_type="2"),
        )
    elif case == "mixed-primary-provider":
        records = (
            _fact(),
            _fact(
                symbol="000001.SZ",
                pit=_pit(
                    provider="other_fundamentals",
                    source_record_id="other-revenue-r0",
                ),
            ),
        )
    else:  # pragma: no cover - the parameter list owns this closed set
        raise AssertionError(f"unsupported forged-row case: {case}")
    return tuple(record.model_dump(mode="python") for record in records)


def _forge_self_consistent_artifact(
    published: PublishedSilverDataset,
    *,
    case: str,
) -> tuple[Path, str]:
    rows = pq.ParquetFile(published.parquet_path).read().to_pylist()
    row = rows[0]
    if case == "wrong-evidence-kind":
        row["evidence_kind"] = "single_metric_observation"
    elif case == "invalid-enum":
        row["statement_type"] = "financial_indicator"
    elif case == "missing-availability":
        pit = dict(cast(dict[str, object], row["pit"]))
        pit["available_at"] = None
        row["pit"] = pit
    elif case == "undeclared-run":
        pit = dict(cast(dict[str, object], row["pit"]))
        pit["ingestion_run_id"] = "undeclared-fundamental-run"
        row["pit"] = pit
    elif case == "provider-mismatch":
        pit = dict(cast(dict[str, object], row["pit"]))
        pit["provider"] = "other_fundamentals"
        row["pit"] = pit
    elif case == "normalization-divergence":
        row["revision_id"] = " revision-0 "
    else:  # pragma: no cover - the parameter list owns this closed set
        raise AssertionError(f"unsupported signed-artifact case: {case}")

    table = pa.Table.from_pylist(
        rows,
        schema=FUNDAMENTAL_FACT_PIT_SPEC.arrow_schema,
    )
    dataset_version = silver._dataset_version(
        table,
        FUNDAMENTAL_FACT_PIT_SPEC,
        published.manifest.quality,
    )
    version_directory = published.version_directory.parent / f"version={dataset_version}"
    version_directory.mkdir()
    parquet_path = version_directory / published.parquet_path.name
    pq.write_table(table, parquet_path)
    manifest_file = published.manifest.files[0].model_copy(
        update={
            "size_bytes": parquet_path.stat().st_size,
            "sha256": sha256_file(parquet_path),
        }
    )
    manifest = published.manifest.model_copy(
        update={
            "dataset_version": dataset_version,
            "files": (manifest_file,),
        }
    )
    manifest_path = version_directory / "manifest.json"
    manifest_path.write_bytes(canonical_manifest_bytes(manifest))
    return manifest_path, sha256_file(manifest_path)


def test_fundamental_fact_spec_is_exact_and_versioned() -> None:
    spec = FUNDAMENTAL_FACT_PIT_SPEC

    assert spec.arrow_schema.equals(_expected_schema(), check_metadata=True)
    assert spec.primary_key == (
        "symbol",
        "statement_type",
        "consolidation_scope",
        "filing_type",
        "period_basis",
        "period_start",
        "period_end",
        "metric",
        "revision_id",
    )
    assert spec.dataset is DatasetName.FUNDAMENTAL_PIT
    assert spec.table == "fundamental_fact_pit"
    assert spec.schema_version == "fundamental_fact_pit.v1"
    assert spec.normalizer_version == "fundamental_fact_pit.normalizer.v1"
    assert spec.date_column == "period_end"


def test_typed_publish_load_and_permutation_are_content_idempotent(
    tmp_path: Path,
) -> None:
    original = _revision(
        0,
        published_at=_PUBLISHED_AT,
        available_at=_AVAILABLE_AT,
    )
    restated = _revision(
        1,
        published_at=datetime(2024, 5, 1, 7, tzinfo=UTC),
        available_at=datetime(2024, 5, 1, 8, tzinfo=UTC),
    )
    q1_published = datetime(2024, 4, 30, 7, tzinfo=UTC)
    q1_available = datetime(2024, 4, 30, 8, tzinfo=UTC)
    q1 = _fact(
        symbol="000001.SZ",
        filing_type=FilingType.Q1,
        period_start=date(2024, 1, 1),
        period_end=date(2024, 3, 31),
        published_at=q1_published,
        source_document_reference="licensed://filing/000001/2024/q1/r0",
        pit=_pit(
            period_end=date(2024, 3, 31),
            published_at=q1_published,
            available_at=q1_available,
            observed_at=q1_available + timedelta(minutes=1),
            ingested_at=q1_available + timedelta(minutes=2),
            source_record_id="filing-000001-q1-revenue-r0",
            source_updated_at=q1_published,
        ),
    )
    records = (*restated, q1, *original)
    layout = _layout(tmp_path)

    first = publish_fundamental_fact_history(
        layout=layout,
        records=records,
        context=_context(),
    )
    second = publish_fundamental_fact_history(
        layout=layout,
        records=tuple(reversed(records)),
        context=_context(run_id="run-fundamentals-002"),
    )
    replayed = load_fundamental_fact_history(
        first.manifest_path,
        expected_manifest_sha256=first.manifest_sha256,
    )

    assert replayed == tuple(sorted(records, key=_record_sort_key))
    assert all(type(record.statement_type) is StatementType for record in replayed)
    assert all(
        type(record.consolidation_scope) is ConsolidationScope for record in replayed
    )
    assert all(type(record.filing_type) is FilingType for record in replayed)
    assert all(type(record.period_basis) is PeriodBasis for record in replayed)
    assert all(type(record.unit) is FundamentalUnit for record in replayed)
    assert all(type(record.revision_status) is RevisionStatus for record in replayed)
    assert {record.source_company_type for record in replayed} == {"1"}
    assert all(
        type(record.publication_time_basis) is PublicationTimeBasis
        for record in replayed
    )
    assert all(type(record.pit) is PITMetadata for record in replayed)
    assert first.created is True
    assert second.created is False
    assert second.version_directory == first.version_directory
    assert second.manifest.dataset_version == first.manifest.dataset_version
    assert second.manifest_sha256 == first.manifest_sha256
    assert first.manifest.primary_key == FUNDAMENTAL_FACT_PIT_SPEC.primary_key
    assert first.manifest.canonical_schema_fingerprint == (
        FUNDAMENTAL_FACT_PIT_SPEC.schema_fingerprint
    )
    assert first.manifest.row_count == len(records)
    assert first.manifest.min_date == date(2023, 12, 31)
    assert first.manifest.max_date == date(2024, 3, 31)
    assert first.manifest.dataset is DatasetName.FUNDAMENTAL_PIT
    stored = pq.ParquetFile(first.parquet_path).read()
    assert stored.schema.equals(_expected_schema(), check_metadata=True)
    assert len(tuple((layout.silver / "dataset=fundamental_pit").glob("version=*"))) == 1


def test_decimal_38_12_boundary_values_round_trip_exactly(tmp_path: Path) -> None:
    maximum = Decimal("99999999999999999999999999.999999999999")
    negative_maximum = Decimal("-99999999999999999999999999.999999999999")
    minimum_quantum = Decimal("0.000000000001")
    records = (
        _fact(metric="maximum_value", value=maximum),
        _fact(metric="minimum_quantum", value=minimum_quantum),
        _fact(metric="negative_maximum", value=negative_maximum),
    )

    published = publish_fundamental_fact_history(
        layout=_layout(tmp_path),
        records=records,
        context=_context(),
    )
    replayed = load_fundamental_fact_history(
        published.manifest_path,
        expected_manifest_sha256=published.manifest_sha256,
    )

    assert {record.metric: record.value for record in replayed} == {
        "maximum_value": maximum,
        "minimum_quantum": minimum_quantum,
        "negative_maximum": negative_maximum,
    }


@pytest.mark.parametrize(
    ("value", "expected_error"),
    [
        pytest.param(
            Decimal("1.1234567890123"),
            "declared scale 12",
            id="thirteen-nonzero-fractional-digits",
        ),
        pytest.param(
            Decimal("1.0000000000000"),
            "declared scale 12",
            id="thirteen-fractional-digits-with-trailing-zero",
        ),
        pytest.param(
            Decimal("0E-100"),
            "declared scale 12",
            id="zero-with-scale-one-hundred",
        ),
        pytest.param(
            Decimal("100000000000000000000000000"),
            "declared integer width 26",
            id="twenty-seven-integer-digits",
        ),
    ],
)
def test_decimal_scale_or_range_rejects_whole_batch_before_layout_creation(
    tmp_path: Path,
    value: Decimal,
    expected_error: str,
) -> None:
    layout = _layout(tmp_path)
    records = (
        _fact(metric="net_profit", value=Decimal("1")),
        _fact(metric="revenue", value=value),
    )

    with pytest.raises(SilverStorageError, match=expected_error):
        publish_fundamental_fact_history(
            layout=layout,
            records=records,
            context=_context(),
        )

    assert not layout.root.exists()
    assert not layout.artifacts_root.exists()


@pytest.mark.parametrize(
    "case",
    [
        "wrong-evidence-kind",
        "missing-availability",
        "missing-source-record-id",
        "missing-revision-id",
        "revision-gap",
        "inconsistent-bundle",
        "inconsistent-company-type",
        "mixed-primary-provider",
    ],
)
def test_generic_publisher_revalidates_fundamental_domain_before_any_write(
    tmp_path: Path,
    case: str,
) -> None:
    rows = _forged_rows(case)
    layout = _layout(tmp_path)

    with pytest.raises(SilverStorageError):
        publish_reference_dataset(
            layout=layout,
            spec=FUNDAMENTAL_FACT_PIT_SPEC,
            rows=rows,
            quality_report=QualityReport(
                dataset=DatasetName.FUNDAMENTAL_PIT,
                row_count=len(rows),
            ),
            context=_context(
                run_id=f"run-forged-{case}",
                providers=(_PROVIDER, "other_fundamentals")
                if case == "mixed-primary-provider"
                else (_PROVIDER,),
            ),
        )

    assert not layout.root.exists()


def test_generic_publisher_rejects_forged_fundamental_quality_report(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    forged_report = QualityReport(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        row_count=1,
        issues=(
            QualityIssue(
                code="forged.warning",
                severity=QualitySeverity.WARNING,
                message="caller evidence was not produced by the domain validator",
            ),
        ),
    )

    with pytest.raises(SilverStorageError, match="does not exactly match"):
        publish_reference_dataset(
            layout=layout,
            spec=FUNDAMENTAL_FACT_PIT_SPEC,
            rows=(_fact().model_dump(mode="python"),),
            quality_report=forged_report,
            context=_context(),
        )

    assert not layout.root.exists()


def test_generic_publisher_rejects_shadow_fundamental_spec_before_any_write(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    shadow_spec = replace(FUNDAMENTAL_FACT_PIT_SPEC)

    with pytest.raises(SilverStorageError, match="FUNDAMENTAL_FACT_PIT_SPEC"):
        publish_reference_dataset(
            layout=layout,
            spec=shadow_spec,
            rows=(_fact().model_dump(mode="python"),),
            quality_report=QualityReport(
                dataset=DatasetName.FUNDAMENTAL_PIT,
                row_count=1,
            ),
            context=_context(),
        )

    assert not layout.root.exists()


@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("provider-mismatch", "providers"),
        ("run-id-omission", "ingestion_run_id"),
        ("future-ingestion", "ingestion time"),
    ],
)
def test_typed_publisher_binds_rows_to_declared_lineage_before_any_write(
    tmp_path: Path,
    case: str,
    expected_error: str,
) -> None:
    layout = _layout(tmp_path)
    if case == "provider-mismatch":
        record = _fact(
            pit=_pit(
                provider="other_fundamentals",
                source_record_id="other-revenue-r0",
            )
        )
        context = _context()
    elif case == "run-id-omission":
        record = _fact(
            pit=_pit(
                ingestion_run_id="undeclared-fundamental-run",
            )
        )
        context = _context()
    else:
        record = _fact()
        context = _context(
            created_at=datetime(2024, 3, 29, 8, tzinfo=UTC),
        )

    with pytest.raises(SilverStorageError, match=expected_error):
        publish_fundamental_fact_history(
            layout=layout,
            records=(record,),
            context=context,
        )

    assert not layout.root.exists()


@pytest.mark.parametrize(
    "field",
    ["revision_id", "source_document_reference"],
)
def test_typed_publisher_rejects_raw_rows_that_normalize_to_other_values(
    tmp_path: Path,
    field: str,
) -> None:
    base = _fact()
    record = base.model_copy(update={field: f" {getattr(base, field)} "})
    assert validate_fundamental_fact_history((record,)).status is QualityStatus.GREEN
    layout = _layout(tmp_path)

    with pytest.raises(SilverStorageError, match="differ from canonical domain values"):
        publish_fundamental_fact_history(
            layout=layout,
            records=(record,),
            context=_context(),
        )

    assert not layout.root.exists()


def test_manifest_hash_and_parquet_byte_tamper_fail_replay(tmp_path: Path) -> None:
    wrong_hash = publish_fundamental_fact_history(
        layout=_layout(tmp_path / "wrong-hash"),
        records=(_fact(),),
        context=_context(),
    )
    with pytest.raises(ManifestIntegrityError, match=r"checksum|SHA-256"):
        load_fundamental_fact_history(
            wrong_hash.manifest_path,
            expected_manifest_sha256="0" * 64,
        )

    parquet_tamper = publish_fundamental_fact_history(
        layout=_layout(tmp_path / "parquet-tamper"),
        records=(_fact(),),
        context=_context(run_id="run-fundamental-parquet-tamper"),
    )
    parquet_tamper.parquet_path.write_bytes(
        parquet_tamper.parquet_path.read_bytes() + b"tamper"
    )

    with pytest.raises(ManifestIntegrityError, match=r"size mismatch|checksum mismatch"):
        load_fundamental_fact_history(
            parquet_tamper.manifest_path,
            expected_manifest_sha256=parquet_tamper.manifest_sha256,
        )


@pytest.mark.parametrize(
    "expected_hash",
    [None, "", "0" * 63, "G" * 64],
)
def test_typed_loader_requires_an_explicit_canonical_manifest_hash(
    tmp_path: Path,
    expected_hash: object,
) -> None:
    with pytest.raises(ValueError, match="explicit lower-case SHA-256"):
        load_fundamental_fact_history(
            tmp_path / "missing-manifest.json",
            expected_manifest_sha256=cast(str, expected_hash),
        )


@pytest.mark.parametrize(
    "case",
    [
        "wrong-evidence-kind",
        "invalid-enum",
        "missing-availability",
        "undeclared-run",
        "provider-mismatch",
        "normalization-divergence",
    ],
)
def test_typed_loader_rejects_self_consistent_signed_invalid_artifact(
    tmp_path: Path,
    case: str,
) -> None:
    published = publish_fundamental_fact_history(
        layout=_layout(tmp_path),
        records=(_fact(),),
        context=_context(),
    )
    forged_manifest_path, forged_manifest_sha256 = _forge_self_consistent_artifact(
        published,
        case=case,
    )

    with pytest.raises(SilverStorageError):
        load_fundamental_fact_history(
            forged_manifest_path,
            expected_manifest_sha256=forged_manifest_sha256,
        )
