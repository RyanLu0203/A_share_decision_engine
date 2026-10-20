from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import ashare_decision_engine.storage.fundamental_replay as fundamental_replay_module
from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDefinition,
    FundamentalMetricDictionary,
    FundamentalMetricProfile,
    FundamentalSourceProjection,
)
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalUnit,
    PeriodBasis,
    StatementType,
)
from ashare_decision_engine.data.normalizers.common import schema_fingerprint
from ashare_decision_engine.data.normalizers.tushare_fundamentals import (
    TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS,
)
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.fundamental_replay import (
    FundamentalReplayIntegrityError,
    load_fundamental_replay,
    publish_fundamental_replay,
)
from ashare_decision_engine.storage.layout import LakeLayout

SHANGHAI = ZoneInfo("Asia/Shanghai")
OBSERVED_AT = datetime(2024, 3, 30, tzinfo=SHANGHAI).astimezone(UTC)
CREATED_AT = datetime(2024, 3, 30, 1, tzinfo=UTC)
PROFILE_ID = "core-income.v1"
SOURCE_SCHEMA_VERSION = "tushare.income.source.v1"
SOURCE_COLUMNS = (*TUSHARE_FUNDAMENTAL_IDENTITY_COLUMNS, "revenue")


def layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def dictionary(*, source_scale: Decimal = Decimal("1")) -> FundamentalMetricDictionary:
    sorted_columns = tuple(sorted(SOURCE_COLUMNS))
    projection = FundamentalSourceProjection(
        statement_type=StatementType.INCOME_STATEMENT,
        comp_type="1",
        source_endpoint="income",
        source_schema_version=SOURCE_SCHEMA_VERSION,
        source_columns=sorted_columns,
        nullable_columns=("revenue",),
        metric_fields=("revenue",),
        source_schema_fingerprint=schema_fingerprint(
            provider="tushare",
            dataset=DatasetName.FUNDAMENTAL_PIT,
            source_schema_version=SOURCE_SCHEMA_VERSION,
            columns=sorted_columns,
        ),
    )
    profile = FundamentalMetricProfile(
        profile_id=PROFILE_ID,
        comp_type="1",
        statement_types=(StatementType.INCOME_STATEMENT,),
        filing_types=(FilingType.FY,),
        consolidation_scopes=(ConsolidationScope.CONSOLIDATED,),
    )
    definition = FundamentalMetricDefinition(
        statement_type=StatementType.INCOME_STATEMENT,
        comp_type="1",
        source_field="revenue",
        metric="revenue",
        unit=FundamentalUnit.CURRENCY,
        currency="CNY",
        period_basis=PeriodBasis.YEAR_TO_DATE,
        source_scale=source_scale,
        required_for_profiles=(PROFILE_ID,),
    )
    return FundamentalMetricDictionary.build(
        dictionary_version="tushare-income-general.v1",
        provider="tushare",
        effective_from=date(2000, 1, 1),
        effective_to=None,
        source_projections=(projection,),
        profiles=(profile,),
        definitions=(definition,),
    )


def cross_company_dictionary() -> FundamentalMetricDictionary:
    base = dictionary()
    base_projection = base.source_projections[0]
    base_definition = base.definitions[0]
    company_two_projection = FundamentalSourceProjection(
        statement_type=base_projection.statement_type,
        comp_type="2",
        source_endpoint=base_projection.source_endpoint,
        source_schema_version=base_projection.source_schema_version,
        source_columns=base_projection.source_columns,
        nullable_columns=base_projection.nullable_columns,
        metric_fields=base_projection.metric_fields,
        source_schema_fingerprint=base_projection.source_schema_fingerprint,
    )
    company_two_definition = FundamentalMetricDefinition(
        statement_type=base_definition.statement_type,
        comp_type="2",
        source_field=base_definition.source_field,
        metric=base_definition.metric,
        unit=base_definition.unit,
        currency=base_definition.currency,
        period_basis=base_definition.period_basis,
        source_scale=base_definition.source_scale,
        required_for_profiles=(),
    )
    return FundamentalMetricDictionary.build(
        dictionary_version="tushare-income-cross-company.v1",
        provider=base.provider,
        effective_from=base.effective_from,
        effective_to=base.effective_to,
        source_projections=(base_projection, company_two_projection),
        profiles=base.profiles,
        definitions=(base_definition, company_two_definition),
    )


def result(
    metric_dictionary: FundamentalMetricDictionary,
    *,
    request_id: str = "fundamental-run-001",
    update_flag: str = "0",
    revenue: str | None = "123.45",
    comp_type: str = "1",
) -> ProviderResult:
    request = DataRequest(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request_id=request_id,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 12, 31),
        symbols=("600000.SH",),
        options={
            "statement_type": StatementType.INCOME_STATEMENT.value,
            "report_type": "1",
            "comp_type": comp_type,
            "metric_dictionary_version": metric_dictionary.dictionary_version,
            "metric_dictionary_fingerprint": metric_dictionary.fingerprint,
        },
    )
    row = {
        "ts_code": "600000.SH",
        "ann_date": "20240328",
        "f_ann_date": "20240329",
        "end_date": "20231231",
        "report_type": "1",
        "comp_type": comp_type,
        "end_type": "4",
        "update_flag": update_flag,
        "revenue": revenue,
    }
    return ProviderResult(
        provider="tushare",
        dataset=DatasetName.FUNDAMENTAL_PIT,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=SOURCE_COLUMNS,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=(row,),
        request_id=request_id,
        source_schema_version=SOURCE_SCHEMA_VERSION,
    )


def publish_pipeline(
    tmp_path: Path,
    *,
    metric_dictionary: FundamentalMetricDictionary | None = None,
):
    lake = layout(tmp_path)
    selected_dictionary = metric_dictionary or dictionary()
    bronze = publish_bronze_result(
        layout=lake,
        result=result(selected_dictionary),
    )
    published = publish_fundamental_replay(
        layout=lake,
        bronze_reference=bronze.reference,
        metric_dictionary=selected_dictionary,
        profile_id=PROFILE_ID,
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=CREATED_AT,
    )
    return lake, bronze, published


def test_publish_and_load_replay_are_exact_and_dictionary_self_contained(
    tmp_path: Path,
) -> None:
    lake, bronze, published = publish_pipeline(tmp_path)

    assert published.attestation.bronze_manifest == bronze.reference
    assert published.attestation.dictionary_manifest == published.dictionary.reference
    assert (
        published.attestation.dictionary_bytes_sha256
        == published.dictionary.reference.sha256
    )
    assert published.attestation.silver_manifest.sha256 == published.silver.manifest_sha256
    assert published.attestation.raw_row_count == 1
    assert published.attestation.fact_row_count == 1
    assert published.reference.path.startswith(
        "_metadata/fundamental-replays/replay_sha256="
    )

    replayed = load_fundamental_replay(lake.root, published.reference)

    assert replayed.attestation == published.attestation
    assert replayed.bronze.reference == bronze.reference
    assert replayed.dictionary.reference == published.dictionary.reference
    assert replayed.facts == published.normalized.records
    assert {fact.source_company_type for fact in replayed.facts} == {"1"}
    assert replayed.silver_manifest.sha256 == published.silver.manifest_sha256


def test_exact_retry_is_idempotent(tmp_path: Path) -> None:
    lake, bronze, first = publish_pipeline(tmp_path)

    second = publish_fundamental_replay(
        layout=lake,
        bronze_reference=bronze.reference,
        metric_dictionary=first.dictionary.dictionary,
        profile_id=PROFILE_ID,
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=CREATED_AT,
    )

    assert second.reference == first.reference
    assert not second.created
    assert not second.dictionary.created
    assert not second.silver.created


def test_replay_rejects_tampered_attestation_bytes(tmp_path: Path) -> None:
    lake, _, published = publish_pipeline(tmp_path)
    published.path.write_bytes(published.path.read_bytes() + b" ")

    with pytest.raises(FundamentalReplayIntegrityError, match="exact reference"):
        load_fundamental_replay(lake.root, published.reference)


def test_replay_rejects_tampered_dictionary_bytes(tmp_path: Path) -> None:
    lake, _, published = publish_pipeline(tmp_path)
    published.dictionary.path.write_bytes(published.dictionary.path.read_bytes() + b" ")

    with pytest.raises(FundamentalReplayIntegrityError, match="dictionary checksum"):
        load_fundamental_replay(lake.root, published.reference)


def test_replay_rejects_tampered_silver_file(tmp_path: Path) -> None:
    lake, _, published = publish_pipeline(tmp_path)
    published.silver.parquet_path.write_bytes(
        published.silver.parquet_path.read_bytes() + b"tamper"
    )

    with pytest.raises(FundamentalReplayIntegrityError, match="file size mismatch"):
        load_fundamental_replay(lake.root, published.reference)


def test_original_only_and_profile_completeness_fail_before_silver(
    tmp_path: Path,
) -> None:
    lake = layout(tmp_path)
    selected_dictionary = dictionary()
    revised = publish_bronze_result(
        layout=lake,
        result=result(selected_dictionary, update_flag="1"),
    )

    with pytest.raises(FundamentalReplayIntegrityError, match="original-only"):
        publish_fundamental_replay(
            layout=lake,
            bronze_reference=revised.reference,
            metric_dictionary=selected_dictionary,
            profile_id=PROFILE_ID,
            code_commit="commit-fixture",
            config_hash="config-fixture",
            created_at=CREATED_AT,
        )
    assert not (lake.silver / "dataset=fundamental_pit").exists()

    missing = publish_bronze_result(
        layout=lake,
        result=result(
            selected_dictionary,
            request_id="fundamental-run-002",
            revenue=None,
        ),
    )
    with pytest.raises(FundamentalReplayIntegrityError, match="EMPTY_DATASET"):
        publish_fundamental_replay(
            layout=lake,
            bronze_reference=missing.reference,
            metric_dictionary=selected_dictionary,
            profile_id=PROFILE_ID,
            code_commit="commit-fixture",
            config_hash="config-fixture",
            created_at=CREATED_AT,
        )
    assert not (lake.silver / "dataset=fundamental_pit").exists()


def test_publish_rejects_profile_company_type_mismatch_before_artifact_writes(
    tmp_path: Path,
) -> None:
    lake = layout(tmp_path)
    selected_dictionary = cross_company_dictionary()
    bronze = publish_bronze_result(
        layout=lake,
        result=result(selected_dictionary, comp_type="2"),
    )

    with pytest.raises(FundamentalReplayIntegrityError, match="profile comp_type"):
        publish_fundamental_replay(
            layout=lake,
            bronze_reference=bronze.reference,
            metric_dictionary=selected_dictionary,
            profile_id=PROFILE_ID,
            code_commit="commit-fixture",
            config_hash="config-fixture",
            created_at=CREATED_AT,
        )

    assert not (lake.silver / "dataset=fundamental_pit").exists()
    assert not (lake.silver / "_metadata/fundamental-metric-dictionaries").exists()


def test_load_rejects_legacy_attestation_with_profile_company_type_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lake = layout(tmp_path)
    selected_dictionary = cross_company_dictionary()
    bronze = publish_bronze_result(
        layout=lake,
        result=result(selected_dictionary, comp_type="2"),
    )

    def bypass_profile_gate(records: object, **_: object) -> object:
        return records

    with monkeypatch.context() as patcher:
        patcher.setattr(
            fundamental_replay_module,
            "require_fundamental_profile_completeness",
            bypass_profile_gate,
        )
        legacy = fundamental_replay_module.publish_fundamental_replay(
            layout=lake,
            bronze_reference=bronze.reference,
            metric_dictionary=selected_dictionary,
            profile_id=PROFILE_ID,
            code_commit="commit-fixture",
            config_hash="config-fixture",
            created_at=CREATED_AT,
        )

    with pytest.raises(FundamentalReplayIntegrityError, match="profile comp_type"):
        load_fundamental_replay(lake.root, legacy.reference)


def test_replay_rejects_causally_impossible_created_at(tmp_path: Path) -> None:
    lake = layout(tmp_path)
    selected_dictionary = dictionary()
    bronze = publish_bronze_result(layout=lake, result=result(selected_dictionary))

    with pytest.raises(FundamentalReplayIntegrityError, match="precedes"):
        publish_fundamental_replay(
            layout=lake,
            bronze_reference=bronze.reference,
            metric_dictionary=selected_dictionary,
            profile_id=PROFILE_ID,
            code_commit="commit-fixture",
            config_hash="config-fixture",
            created_at=OBSERVED_AT - timedelta(seconds=1),
        )


def test_existing_same_content_with_different_context_cannot_claim_lineage(
    tmp_path: Path,
) -> None:
    lake, bronze, _ = publish_pipeline(tmp_path)

    with pytest.raises(FundamentalReplayIntegrityError, match="Silver manifest"):
        publish_fundamental_replay(
            layout=lake,
            bronze_reference=bronze.reference,
            metric_dictionary=dictionary(),
            profile_id=PROFILE_ID,
            code_commit="different-commit",
            config_hash="config-fixture",
            created_at=CREATED_AT,
        )
