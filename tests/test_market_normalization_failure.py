from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from typing import NoReturn
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel, Field, ValidationError

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    PITMetadata,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers import (
    TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
)
from ashare_decision_engine.data.normalizers.common import NormalizationError
from ashare_decision_engine.data.quality import (
    DataQualityError,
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
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    validate_calendar_coverage,
)
from ashare_decision_engine.storage import market_normalization as normalization_module
from ashare_decision_engine.storage import (
    market_normalization_failure as failure_module,
)
from ashare_decision_engine.storage.bronze import (
    LoadedBronzeResult,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC, DAILY_INDICATOR_SPEC
from ashare_decision_engine.storage.market_normalization import (
    MarketNormalizationDidNotFailError,
    MarketNormalizationIntegrityError,
    derive_primary_market_normalization_failure,
)
from ashare_decision_engine.storage.market_normalization_failure import (
    MARKET_NORMALIZATION_FAILURE_FORMAT_VERSION,
    MarketNormalizationFailureIntegrityError,
    MarketNormalizationFailureWriteConflictError,
    canonical_market_normalization_failure_bytes,
    load_market_normalization_failure,
    market_normalization_failure_reference,
    publish_market_normalization_failure,
    verify_market_normalization_failure_replay,
)
from ashare_decision_engine.storage.partitioned_io import (
    PartitionedManifestIntegrityError,
    load_partitioned_manifest,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    ManifestRef,
    PartitionKey,
    SourceRunLineage,
)
from ashare_decision_engine.storage.reference import (
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import SilverWriteContext
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot
from ashare_decision_engine.storage.universe_artifact import (
    load_expected_universe_artifact,
    write_expected_universe_artifact,
)

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 8, 30, tzinfo=UTC)
CREATED_AT = OBSERVED_AT + timedelta(minutes=30)
SHANGHAI = ZoneInfo("Asia/Shanghai")

DAILY_ROW: dict[str, object] = {
    "ts_code": "600000.SH",
    "trade_date": "20260901",
    "open": "10.10",
    "high": "10.80",
    "low": "9.90",
    "close": "10.50",
    "pre_close": "10.00",
    "vol": "525152.77",
    "amount": "546159.0",
}


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _daily_result(
    *,
    run_id: str = "run-primary",
    row: dict[str, object] | None = None,
    rows: tuple[dict[str, object], ...] | None = None,
    provider: str = "tushare",
    symbols: tuple[str, ...] = ("600000.SH",),
    source_schema_version: str = "tushare.daily.unadjusted.source.v1",
) -> ProviderResult:
    actual_rows = (dict(DAILY_ROW if row is None else row),) if rows is None else rows
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=symbols,
        options={},
    )
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=tuple(DAILY_ROW),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if actual_rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=actual_rows,
        request_id=run_id,
        source_schema_version=source_schema_version,
    )


def _load(layout: LakeLayout, result: ProviderResult) -> LoadedBronzeResult:
    published = publish_bronze_result(layout=layout, result=result)
    return load_bronze_result(layout.root, published.reference)


def _scope(*, symbol: str = "600000.SH") -> BatchScope:
    return BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=None,
        symbols=(symbol,),
        full_expected_universe=False,
    )


def _publish(
    layout: LakeLayout,
    primary: LoadedBronzeResult,
    *,
    source_runs: tuple[SourceRunLineage, ...] | None = None,
    scope: BatchScope | None = None,
    normalizer_version: str = TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
):
    return publish_market_normalization_failure(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        normalizer_version=normalizer_version,
        created_at=CREATED_AT,
        primary_run_id=primary.result.request_id,
        source_runs=(primary.source_lineage,) if source_runs is None else source_runs,
        parent_dataset_version="1" * 64,
        scope=_scope() if scope is None else scope,
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )


def _failure_root(layout: LakeLayout) -> Path:
    return layout.silver / "_metadata/dataset=daily_bar/normalization-failures"


def _write_raw_failure(
    layout: LakeLayout, payload: bytes, *, run_id: str = "run-primary"
) -> ManifestRef:
    digest = hashlib.sha256(payload).hexdigest()
    reference = ManifestRef(
        path=(
            "_metadata/dataset=daily_bar/normalization-failures/"
            f"run_id={run_id}/failure_sha256={digest}/failure.json"
        ),
        sha256=digest,
    )
    target = layout.silver.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return reference


def test_invalid_tushare_row_publish_load_replay_and_idempotence(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    invalid = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "not-a-symbol"}))

    first = _publish(layout, invalid)
    second = _publish(layout, invalid)
    loaded = load_market_normalization_failure(layout=layout, reference=first.reference)
    replayed = verify_market_normalization_failure_replay(
        layout=layout,
        reference=first.reference,
        spec=DAILY_BAR_SPEC,
    )

    assert first.created is True
    assert second.created is False
    assert second.reference == first.reference
    assert first.path == second.path == loaded.path
    assert first.artifact.format_version == MARKET_NORMALIZATION_FAILURE_FORMAT_VERSION
    assert first.artifact.outcome == "normalization_failed"
    assert first.artifact.observed_rows == 1
    assert first.artifact.accepted_rows == 0
    assert first.artifact.rejected_rows == 1
    assert first.artifact.failure.kind == "provider_value_or_semantics"
    assert first.artifact.failure.exception_type == "NormalizationError"
    assert first.artifact.source_runs == (invalid.source_lineage,)
    assert first.path.read_bytes() == canonical_market_normalization_failure_bytes(first.artifact)
    assert first.reference == market_normalization_failure_reference(first.artifact)
    assert first.reference.path == (
        "_metadata/dataset=daily_bar/normalization-failures/run_id=run-primary/"
        f"failure_sha256={first.reference.sha256}/failure.json"
    )
    assert replayed.loaded == loaded
    assert replayed.derived.diagnostic_sha256 == first.artifact.failure.diagnostic_sha256
    assert not list(layout.silver.glob("_metadata/dataset=daily_bar/quality/**/*.json"))
    assert not list(layout.silver.glob("_metadata/dataset=daily_bar/batches/**/*.json"))
    assert not list(layout.silver.glob("dataset=daily_bar/**/*.parquet"))


def test_real_pydantic_and_batch_quality_failures_are_narrowly_classified(
    tmp_path: Path,
) -> None:
    pydantic_layout = _layout(tmp_path / "pydantic")
    non_positive = _load(
        pydantic_layout,
        _daily_result(row={**DAILY_ROW, "open": "0"}),
    )
    pydantic_failure = _publish(pydantic_layout, non_positive)
    assert pydantic_failure.artifact.failure.kind == "canonical_record_validation"
    assert pydantic_failure.artifact.failure.exception_type == "CanonicalRecordValidationError"

    duplicate_layout = _layout(tmp_path / "duplicate")
    duplicate = _load(
        duplicate_layout,
        _daily_result(rows=(dict(DAILY_ROW), dict(DAILY_ROW))),
    )
    duplicate_failure = _publish(duplicate_layout, duplicate)
    assert duplicate_failure.artifact.failure.kind == "canonical_batch_quality"
    assert duplicate_failure.artifact.failure.exception_type == "DataQualityError"


def test_provider_schema_drift_is_evidence_but_cross_provider_is_preflight_rejected(
    tmp_path: Path,
) -> None:
    drift_layout = _layout(tmp_path / "drift")
    drift = _load(
        drift_layout,
        _daily_result(source_schema_version="tushare.daily.unadjusted.source.v2"),
    )
    published = _publish(drift_layout, drift)
    assert published.artifact.failure.kind == "provider_schema"
    assert published.artifact.failure.exception_type == "ProviderSchemaError"

    malformed_layout = _layout(tmp_path / "malformed-symbol")
    malformed = _load(
        malformed_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "AAAAAA.SH"}),
    )
    malformed_failure = _publish(malformed_layout, malformed)
    assert malformed_failure.artifact.failure.kind == "provider_value_or_semantics"

    wrong_layout = _layout(tmp_path / "wrong-provider")
    wrong_provider = _load(wrong_layout, _daily_result(provider="akshare"))
    with pytest.raises(MarketNormalizationIntegrityError, match="provider is not registered"):
        _publish(wrong_layout, wrong_provider)
    assert not _failure_root(wrong_layout).exists()


def test_success_unknown_cross_dataset_scope_and_clock_fail_before_artifact_write(
    tmp_path: Path,
) -> None:
    success_layout = _layout(tmp_path / "success")
    success = _load(success_layout, _daily_result())
    with pytest.raises(MarketNormalizationDidNotFailError, match="succeeded"):
        _publish(success_layout, success)
    assert not _failure_root(success_layout).exists()

    unknown_layout = _layout(tmp_path / "unknown")
    unknown = _load(
        unknown_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    with pytest.raises(
        MarketNormalizationFailureIntegrityError,
        match=r"supplied dataset|immutable.*profile",
    ):
        _publish(unknown_layout, unknown, normalizer_version="daily_bar.normalizer.v1")
    assert not _failure_root(unknown_layout).exists()

    with pytest.raises(
        MarketNormalizationFailureIntegrityError,
        match=r"supplied dataset|immutable.*profile",
    ):
        publish_market_normalization_failure(
            layout=unknown_layout,
            spec=DAILY_INDICATOR_SPEC,
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=CREATED_AT,
            primary_run_id=unknown.result.request_id,
            source_runs=(unknown.source_lineage,),
            parent_dataset_version=None,
            scope=_scope(),
            code_commit="commit-fixture",
            config_hash="config-fixture",
        )

    scope_layout = _layout(tmp_path / "scope")
    scope_splice = _load(
        scope_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="symbols"):
        _publish(scope_layout, scope_splice, scope=_scope(symbol="600001.SH"))
    assert not _failure_root(scope_layout).exists()

    with pytest.raises(MarketNormalizationIntegrityError, match="created_at precedes"):
        publish_market_normalization_failure(
            layout=scope_layout,
            spec=DAILY_BAR_SPEC,
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=OBSERVED_AT - timedelta(seconds=1),
            primary_run_id=scope_splice.result.request_id,
            source_runs=(scope_splice.source_lineage,),
            parent_dataset_version=None,
            scope=_scope(),
            code_commit="commit-fixture",
            config_hash="config-fixture",
        )
    assert not _failure_root(scope_layout).exists()


def test_unknown_runtime_and_non_whitelisted_domain_errors_never_persist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    primary = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}))
    original = normalization_module._NORMALIZER_BINDINGS
    binding = next(item for item in original if item.spec is DAILY_BAR_SPEC)

    def raises_runtime(_result: ProviderResult) -> NoReturn:
        raise RuntimeError("unexpected implementation failure with raw details")

    monkeypatch.setattr(
        normalization_module,
        "_NORMALIZER_BINDINGS",
        tuple(
            replace(item, normalize=raises_runtime) if item is binding else item
            for item in original
        ),
    )
    with pytest.raises(RuntimeError, match="unexpected implementation"):
        _publish(layout, primary)
    assert not _failure_root(layout).exists()

    def raises_unknown_domain(_result: ProviderResult) -> NoReturn:
        raise NormalizationError("unknown template containing provider raw value")

    monkeypatch.setattr(
        normalization_module,
        "_NORMALIZER_BINDINGS",
        tuple(
            replace(item, normalize=raises_unknown_domain) if item.spec is DAILY_BAR_SPEC else item
            for item in original
        ),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="non-whitelisted"):
        _publish(layout, primary)
    assert not _failure_root(layout).exists()


def test_hostile_validation_and_quality_exceptions_are_not_failure_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    primary = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}))
    original = normalization_module._NORMALIZER_BINDINGS

    class HostileModel(BaseModel):
        secret: int = Field(gt=0)

    try:
        HostileModel(secret=0)
    except ValidationError as captured:
        hostile_validation = captured

    def raises_hostile_validation(_result: ProviderResult) -> NoReturn:
        raise hostile_validation

    monkeypatch.setattr(
        normalization_module,
        "_NORMALIZER_BINDINGS",
        tuple(
            replace(item, normalize=raises_hostile_validation)
            if item.spec is DAILY_BAR_SPEC
            else item
            for item in original
        ),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="non-whitelisted"):
        _publish(layout, primary)
    assert not _failure_root(layout).exists()

    hostile_report = QualityReport(
        dataset=DatasetName.DAILY_BAR,
        row_count=1,
        issues=(
            QualityIssue(
                code="HOSTILE_RAW_VALUE",
                severity=QualitySeverity.ERROR,
                message="raw secret",
            ),
        ),
    )

    def raises_hostile_quality(_result: ProviderResult) -> NoReturn:
        raise DataQualityError(hostile_report)

    monkeypatch.setattr(
        normalization_module,
        "_NORMALIZER_BINDINGS",
        tuple(
            replace(item, normalize=raises_hostile_quality) if item.spec is DAILY_BAR_SPEC else item
            for item in original
        ),
    )
    with pytest.raises(MarketNormalizationIntegrityError, match="non-whitelisted"):
        _publish(layout, primary)
    assert not _failure_root(layout).exists()


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("duplicate", "duplicate JSON key"),
        ("unknown-version", "unknown market-normalization failure format_version"),
        ("whitespace", "not canonical JSON"),
        ("coercion", "contract validation failed"),
    ],
)
def test_loader_rejects_duplicate_unknown_noncanonical_and_coerced_json(
    tmp_path: Path,
    mutation: str,
    message: str,
) -> None:
    layout = _layout(tmp_path)
    primary = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}))
    published = _publish(layout, primary)
    payload = canonical_market_normalization_failure_bytes(published.artifact)
    raw = json.loads(payload)
    if mutation == "duplicate":
        payload = payload.replace(
            b'{"accepted_rows":',
            b'{"accepted_rows":0,"accepted_rows":',
            1,
        )
    elif mutation == "unknown-version":
        raw["format_version"] = "market-normalization-failure.v2"
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    elif mutation == "whitespace":
        payload = b" " + payload
    else:
        raw["observed_rows"] = "1"
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    reference = _write_raw_failure(layout, payload)

    with pytest.raises(MarketNormalizationFailureIntegrityError, match=message):
        load_market_normalization_failure(layout=layout, reference=reference)


def test_hash_path_symlink_and_no_clobber_fail_closed(tmp_path: Path) -> None:
    hash_layout = _layout(tmp_path / "hash")
    hash_primary = _load(
        hash_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    hash_published = _publish(hash_layout, hash_primary)
    hash_published.path.write_bytes(b"tampered")
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="checksum"):
        load_market_normalization_failure(
            layout=hash_layout,
            reference=hash_published.reference,
        )

    unsafe_ref = ManifestRef.model_construct(
        path="../failure.json",
        sha256=hash_published.reference.sha256,
    )
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="canonical"):
        load_market_normalization_failure(layout=hash_layout, reference=unsafe_ref)

    symlink_layout = _layout(tmp_path / "symlink")
    symlink_primary = _load(
        symlink_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (symlink_layout.silver / "_metadata").symlink_to(outside, target_is_directory=True)
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="symbolic link"):
        _publish(symlink_layout, symlink_primary)
    assert tuple(outside.iterdir()) == ()

    conflict_layout = _layout(tmp_path / "conflict")
    conflict_primary = _load(
        conflict_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    conflict_published = _publish(conflict_layout, conflict_primary)
    conflict_published.path.write_bytes(b"different immutable bytes")
    with pytest.raises(MarketNormalizationFailureWriteConflictError, match="different bytes"):
        _publish(conflict_layout, conflict_primary)
    assert conflict_published.path.read_bytes() == b"different immutable bytes"


def test_replay_rejects_artifact_bronze_primary_and_supporting_splices(tmp_path: Path) -> None:
    artifact_layout = _layout(tmp_path / "artifact")
    artifact_primary = _load(
        artifact_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    artifact_published = _publish(artifact_layout, artifact_primary)
    forged = artifact_published.artifact.model_copy(
        update={
            "failure": artifact_published.artifact.failure.model_copy(
                update={"diagnostic_sha256": "f" * 64}
            )
        }
    )
    forged_payload = canonical_market_normalization_failure_bytes(forged)
    forged_ref = _write_raw_failure(artifact_layout, forged_payload)
    with pytest.raises(MarketNormalizationFailureIntegrityError, match=r"differs.*replay"):
        verify_market_normalization_failure_replay(
            layout=artifact_layout,
            reference=forged_ref,
            spec=DAILY_BAR_SPEC,
        )

    bronze_layout = _layout(tmp_path / "bronze")
    bronze_primary = _load(
        bronze_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    bronze_published = _publish(bronze_layout, bronze_primary)
    bronze_primary.payload_path.write_bytes(b"tampered Bronze")
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="Bronze replay"):
        verify_market_normalization_failure_replay(
            layout=bronze_layout,
            reference=bronze_published.reference,
            spec=DAILY_BAR_SPEC,
        )

    lineage_layout = _layout(tmp_path / "lineage")
    lineage_primary = _load(
        lineage_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    lineage_supporting = _load(
        lineage_layout,
        _daily_result(run_id="run-supporting", row={**DAILY_ROW, "open": "0"}),
    )
    lineages = tuple(
        sorted(
            (lineage_primary.source_lineage, lineage_supporting.source_lineage),
            key=lambda item: item.sort_key,
        )
    )
    lineage_published = _publish(lineage_layout, lineage_primary, source_runs=lineages)

    forged_lineage = lineage_supporting.source_lineage.model_copy(
        update={"request_fingerprint": "e" * 64},
    )
    forged_sources = tuple(
        sorted(
            (lineage_primary.source_lineage, forged_lineage),
            key=lambda item: item.sort_key,
        )
    )
    forged_supporting_artifact = lineage_published.artifact.model_copy(
        update={"source_runs": forged_sources}
    )
    supporting_payload = canonical_market_normalization_failure_bytes(forged_supporting_artifact)
    supporting_ref = _write_raw_failure(lineage_layout, supporting_payload)
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="lineage"):
        verify_market_normalization_failure_replay(
            layout=lineage_layout,
            reference=supporting_ref,
            spec=DAILY_BAR_SPEC,
        )

    primary_splice = lineage_published.artifact.model_copy(
        update={"primary_run_id": "run-supporting"}
    )
    primary_payload = canonical_market_normalization_failure_bytes(primary_splice)
    primary_ref = _write_raw_failure(
        lineage_layout,
        primary_payload,
        run_id="run-supporting",
    )
    with pytest.raises(MarketNormalizationFailureIntegrityError, match=r"differs.*replay"):
        verify_market_normalization_failure_replay(
            layout=lineage_layout,
            reference=primary_ref,
            spec=DAILY_BAR_SPEC,
        )

    lineage_supporting.payload_path.write_bytes(b"tampered supporting Bronze")
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="Bronze replay"):
        verify_market_normalization_failure_replay(
            layout=lineage_layout,
            reference=lineage_published.reference,
            spec=DAILY_BAR_SPEC,
        )


def _reference_context(provider: str) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(f"run-{provider}",),
        providers=(provider,),
        request_fingerprints=(f"request-{provider}",),
        source_schema_fingerprints=(f"schema-{provider}",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )


def _pit(event_date: date, *, provider: str) -> PITMetadata:
    event_time = datetime.combine(event_date, time(), tzinfo=SHANGHAI)
    observed = event_time.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event_time,
        available_at=observed,
        observed_at=observed,
        ingested_at=observed,
        provider=provider,
        ingestion_run_id=f"run-{provider}",
    )


def _publish_universe(layout: LakeLayout):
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
        pit=_pit(date(2020, 1, 1), provider="security"),
    )
    security_dataset = publish_security_master_history(
        layout=layout,
        records=(security,),
        context=_reference_context("security"),
    )
    calendar_records = derive_open_session_links(
        (
            TradingSessionRecord(
                exchange=Exchange.SSE,
                session_date=TRADE_DATE,
                is_open=True,
                open_time=time(9, 30),
                close_time=time(15),
                rule_version="cn-cash-v1",
                pit=_pit(TRADE_DATE, provider="calendar"),
            ),
        )
    )
    calendar_dataset = publish_trading_calendar(
        layout=layout,
        records=calendar_records,
        quality_report=validate_calendar_coverage(
            calendar_records,
            start_date=TRADE_DATE,
            end_date=TRADE_DATE,
            exchanges=(Exchange.SSE,),
        ),
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        exchanges=(Exchange.SSE,),
        context=_reference_context("calendar"),
    )
    security_ref = ManifestRef(
        path=security_dataset.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=security_dataset.manifest_sha256,
    )
    calendar_ref = ManifestRef(
        path=calendar_dataset.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=calendar_dataset.manifest_sha256,
    )
    snapshot = load_expected_universe_snapshot(
        security_master_manifest_path=security_dataset.manifest_path,
        security_master_manifest_sha256=security_dataset.manifest_sha256,
        calendar_manifest_path=calendar_dataset.manifest_path,
        calendar_manifest_sha256=calendar_dataset.manifest_sha256,
        decision_time=datetime(2026, 9, 1, 15, 10, tzinfo=SHANGHAI),
        trade_date=TRADE_DATE,
        exchanges=(Exchange.SSE,),
    )
    return write_expected_universe_artifact(
        layout.silver,
        snapshot,
        security_master_manifest=security_ref,
        calendar_manifest=calendar_ref,
    )


def test_full_universe_exact_ref_is_required_and_universe_tamper_breaks_replay(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    universe = _publish_universe(layout)
    snapshot = load_expected_universe_artifact(layout.silver, universe.ref)
    primary = _load(
        layout,
        _daily_result(
            row={**DAILY_ROW, "ts_code": "invalid"},
            symbols=(),
        ),
    )
    scope = BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=universe.ref,
        symbols=(),
        full_expected_universe=True,
    )

    with pytest.raises(MarketNormalizationIntegrityError, match="exact snapshot reference"):
        derive_primary_market_normalization_failure(
            spec=DAILY_BAR_SPEC,
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            primary_run_id=primary.result.request_id,
            source_runs=(primary.source_lineage,),
            bronze_results=(primary,),
            scope=scope,
            expected_universe=snapshot,
            created_at=CREATED_AT,
            expected_universe_reference=None,
        )

    published = publish_market_normalization_failure(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
        created_at=CREATED_AT,
        primary_run_id=primary.result.request_id,
        source_runs=(primary.source_lineage,),
        parent_dataset_version=None,
        scope=scope,
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    assert published.artifact.scope.expected_universe_snapshot == universe.ref

    universe.path.write_bytes(b"tampered universe")
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="expected-universe replay"):
        verify_market_normalization_failure_replay(
            layout=layout,
            reference=published.reference,
            spec=DAILY_BAR_SPEC,
        )


def test_failure_artifact_is_not_a_partitioned_manifest(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    primary = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}))
    published = _publish(layout, primary)

    with pytest.raises(PartitionedManifestIntegrityError, match=r"unknown.*format_version"):
        load_partitioned_manifest(
            published.path,
            expected_sha256=published.reference.sha256,
        )


def test_artifact_contract_rejects_cross_dataset_source_paths_and_duplicate_runs(
    tmp_path: Path,
) -> None:
    cross_layout = _layout(tmp_path / "cross")
    cross_primary = _load(
        cross_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    cross_published = _publish(cross_layout, cross_primary)
    wrong_source_ref = ManifestRef(
        path=cross_primary.reference.path.replace(
            "dataset=daily_bar",
            "dataset=daily_indicator",
        ),
        sha256=cross_primary.reference.sha256,
    )
    wrong_lineage = cross_primary.source_lineage.model_copy(
        update={"source_manifest": wrong_source_ref}
    )
    forged = cross_published.artifact.model_copy(update={"source_runs": (wrong_lineage,)})
    forged_ref = _write_raw_failure(
        cross_layout,
        canonical_market_normalization_failure_bytes(forged),
    )
    with pytest.raises(
        MarketNormalizationFailureIntegrityError,
        match=r"source manifest path.*artifact dataset",
    ):
        load_market_normalization_failure(layout=cross_layout, reference=forged_ref)

    duplicate_layout = _layout(tmp_path / "duplicate")
    duplicate_primary = _load(
        duplicate_layout,
        _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}),
    )
    duplicate_ref = ManifestRef(
        path=duplicate_primary.reference.path.replace(
            "provider=tushare",
            "provider=akshare",
        ),
        sha256="f" * 64,
    )
    duplicate_run = SourceRunLineage.model_construct(
        run_id=duplicate_primary.source_lineage.run_id,
        provider="akshare",
        request_fingerprint="e" * 64,
        source_schema_fingerprint="d" * 64,
        source_manifest=duplicate_ref,
    )
    source_runs = tuple(
        sorted(
            (duplicate_primary.source_lineage, duplicate_run),
            key=lambda item: item.sort_key,
        )
    )
    with pytest.raises(MarketNormalizationFailureIntegrityError, match="repeat a run_id"):
        _publish(duplicate_layout, duplicate_primary, source_runs=source_runs)
    assert not _failure_root(duplicate_layout).exists()


def test_hard_link_publish_point_survives_late_fsync_failure_and_retry_converges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    primary = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}))
    real_fsync_directory = failure_module._fsync_directory

    def fail_after_publish(path: Path) -> None:
        if path.name.startswith("failure_sha256="):
            raise OSError("injected post-link fsync failure")
        real_fsync_directory(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(failure_module, "_fsync_directory", fail_after_publish)
        with pytest.raises(OSError, match="post-link fsync"):
            _publish(layout, primary)

    published_files = list(_failure_root(layout).glob("**/failure.json"))
    assert len(published_files) == 1
    assert not list(layout.staging.glob("market-normalization-failure-*.json.tmp"))

    retried = _publish(layout, primary)
    assert retried.created is False
    assert retried.path == published_files[0].resolve(strict=True)


def test_cross_dataset_version_constant_is_not_accepted_even_with_valid_bronze(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    primary = _load(layout, _daily_result(row={**DAILY_ROW, "ts_code": "invalid"}))

    with pytest.raises(MarketNormalizationFailureIntegrityError, match=r"immutable.*profile"):
        _publish(
            layout,
            primary,
            normalizer_version=TUSHARE_DAILY_INDICATOR_PRIMARY_ALL_IN_SCOPE_V1,
        )
    assert not _failure_root(layout).exists()
