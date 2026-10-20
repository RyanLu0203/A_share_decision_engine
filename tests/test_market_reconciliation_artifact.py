from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal

import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.market_reconciliation import (
    DailyBarReconciliationReport,
    daily_bar_reconciliation_report_sha256,
)
from ashare_decision_engine.data.normalizers import (
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.storage import market_reconciliation as reconciliation_module
from ashare_decision_engine.storage.bronze import (
    LoadedBronzeResult,
    load_bronze_result,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.market_normalization import (
    derive_daily_bar_reconciliation,
)
from ashare_decision_engine.storage.market_reconciliation import (
    MARKET_RECONCILIATION_FORMAT_VERSION,
    MarketReconciliationArtifact,
    MarketReconciliationIntegrityError,
    MarketReconciliationWriteConflictError,
    PublishedMarketReconciliation,
    canonical_market_reconciliation_bytes,
    derive_market_reconciliation_artifact,
    load_market_reconciliation,
    market_reconciliation_reference,
    publish_market_reconciliation,
    verify_market_reconciliation_replay,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    ManifestRef,
    PartitionKey,
    SourceRunLineage,
)

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 7, 10, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 1, 8, tzinfo=UTC)
SYMBOLS = ("000001.SZ", "600000.SH")

PRIMARY_ROWS: tuple[dict[str, object], ...] = (
    {
        "ts_code": "600000.SH",
        "trade_date": "20260901",
        "open": "10.10",
        "high": "10.80",
        "low": "9.90",
        "close": "10.50",
        "pre_close": "10.00",
        "vol": "1000",
        "amount": "1040",
    },
    {
        "ts_code": "000001.SZ",
        "trade_date": "20260901",
        "open": "12.00",
        "high": "12.50",
        "low": "11.80",
        "close": "12.20",
        "pre_close": "12.00",
        "vol": "2000",
        "amount": "2440",
    },
)

SECONDARY_ROWS: tuple[dict[str, object], ...] = (
    {
        "date": "2026-09-01",
        "code": "sh.600000",
        "open": "10.10",
        "high": "10.80",
        "low": "9.90",
        "close": "10.50",
        "preclose": "10.00",
        "volume": "100000",
        "amount": "1040000",
        "adjustflag": "3",
        "tradestatus": "1",
    },
    {
        "date": "2026-09-01",
        "code": "sz.000001",
        "open": "12.00",
        "high": "12.50",
        "low": "11.80",
        "close": "12.20",
        "preclose": "12.00",
        "volume": "200000",
        "amount": "2440000",
        "adjustflag": "3",
        "tradestatus": "1",
    },
)


@dataclass(frozen=True, slots=True)
class _Inputs:
    layout: LakeLayout
    primary_run_id: str
    secondary_run_id: str
    source_runs: tuple[SourceRunLineage, ...]
    bronze_results: tuple[LoadedBronzeResult, ...]
    scope: BatchScope
    report: DailyBarReconciliationReport


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _provider_result(
    *,
    provider: Literal["tushare", "baostock"],
    run_id: str,
    rows: tuple[dict[str, object], ...],
) -> ProviderResult:
    options: dict[str, object] = (
        {} if provider == "tushare" else {"frequency": "d", "adjustflag": "3"}
    )
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=SYMBOLS,
        options=options,
    )
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=(
            tuple(rows[0])
            if rows
            else (tuple(PRIMARY_ROWS[0]) if provider == "tushare" else tuple(SECONDARY_ROWS[0]))
        ),
        source_header_evidence=(
            SourceHeaderEvidence.OBSERVED
            if rows
            else SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION
        ),
        rows=rows,
        request_id=run_id,
        source_schema_version=(
            "tushare.daily.unadjusted.source.v1"
            if provider == "tushare"
            else BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
        ),
    )


def _inputs(
    tmp_path: Path,
    *,
    suffix: str = "a",
    outcome: Literal["green", "amber", "red"] = "green",
) -> _Inputs:
    layout = _layout(tmp_path)
    primary_run_id = f"primary-{suffix}"
    secondary_run_id = f"secondary-{suffix}"
    secondary_rows = SECONDARY_ROWS
    if outcome == "amber":
        secondary_rows = SECONDARY_ROWS[:1]
    elif outcome == "red":
        secondary_rows = (
            {**SECONDARY_ROWS[0], "close": "10.70"},
            SECONDARY_ROWS[1],
        )
    primary = publish_bronze_result(
        layout=layout,
        result=_provider_result(
            provider="tushare",
            run_id=primary_run_id,
            rows=PRIMARY_ROWS,
        ),
    )
    secondary = publish_bronze_result(
        layout=layout,
        result=_provider_result(
            provider="baostock",
            run_id=secondary_run_id,
            rows=secondary_rows,
        ),
    )
    loaded_by_run_id = {
        primary_run_id: load_bronze_result(layout.root, primary.reference),
        secondary_run_id: load_bronze_result(layout.root, secondary.reference),
    }
    source_runs = tuple(
        sorted(
            (primary.source_lineage, secondary.source_lineage),
            key=lambda source: source.sort_key,
        )
    )
    bronze_results = tuple(loaded_by_run_id[source.run_id] for source in source_runs)
    scope = BatchScope(
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        affected_partitions=(PartitionKey(year=2026, month=9),),
        expected_universe_snapshot=None,
        symbols=SYMBOLS,
        full_expected_universe=False,
    )
    report = derive_daily_bar_reconciliation(
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        expected_universe=None,
        created_at=CREATED_AT,
    ).report
    return _Inputs(
        layout=layout,
        primary_run_id=primary_run_id,
        secondary_run_id=secondary_run_id,
        source_runs=source_runs,
        bronze_results=bronze_results,
        scope=scope,
        report=report,
    )


def _publish(
    inputs: _Inputs,
    *,
    supplied_report: DailyBarReconciliationReport | None = None,
    created_at: datetime = CREATED_AT,
) -> PublishedMarketReconciliation:
    return publish_market_reconciliation(
        layout=inputs.layout,
        created_at=created_at,
        primary_run_id=inputs.primary_run_id,
        secondary_run_id=inputs.secondary_run_id,
        source_runs=inputs.source_runs,
        scope=inputs.scope,
        supplied_report=inputs.report if supplied_report is None else supplied_report,
        parent_dataset_version="1" * 64,
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )


def _reconciliation_root(layout: LakeLayout) -> Path:
    return layout.silver / "_metadata/dataset=daily_bar/reconciliations"


def _write_raw_artifact(
    inputs: _Inputs,
    payload: bytes,
) -> ManifestRef:
    digest = sha256_bytes(payload)
    reference = ManifestRef(
        path=PurePosixPath(
            "_metadata",
            "dataset=daily_bar",
            "reconciliations",
            f"primary_run_id={inputs.primary_run_id}",
            f"secondary_run_id={inputs.secondary_run_id}",
            f"reconciliation_sha256={digest}",
            "reconciliation.json",
        ).as_posix(),
        sha256=digest,
    )
    target = inputs.layout.silver.joinpath(*PurePosixPath(reference.path).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return reference


def test_round_trip_is_canonical_content_addressed_and_idempotent(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path, outcome="amber")
    derived_artifact = derive_market_reconciliation_artifact(
        created_at=CREATED_AT,
        primary_run_id=inputs.primary_run_id,
        secondary_run_id=inputs.secondary_run_id,
        source_runs=inputs.source_runs,
        bronze_results=inputs.bronze_results,
        scope=inputs.scope,
        expected_universe=None,
        supplied_report=inputs.report,
        parent_dataset_version="1" * 64,
        code_commit="commit-fixture",
        config_hash="config-fixture",
    )
    published = _publish(inputs)

    assert published.artifact == derived_artifact
    assert published.artifact.format_version == MARKET_RECONCILIATION_FORMAT_VERSION
    assert published.artifact.report.status is QualityStatus.AMBER
    assert published.artifact.report.missing_secondary_count == 1
    assert published.artifact.report.conflict_count == 0
    assert (
        published.artifact.accepted_content_hash == published.derived.primary.accepted_content_hash
    )
    assert (
        published.artifact.primary_content_sha256
        == published.artifact.report.primary_content_sha256
    )
    assert (
        published.artifact.secondary_content_sha256
        == published.artifact.report.secondary_content_sha256
    )
    assert published.artifact.report_sha256 == daily_bar_reconciliation_report_sha256(
        published.artifact.report
    )
    assert published.reference == market_reconciliation_reference(published.artifact)
    assert published.reference.sha256 == sha256_bytes(
        canonical_market_reconciliation_bytes(published.artifact)
    )
    assert published.reference.path == (
        "_metadata/dataset=daily_bar/reconciliations/"
        f"primary_run_id={inputs.primary_run_id}/"
        f"secondary_run_id={inputs.secondary_run_id}/"
        f"reconciliation_sha256={published.reference.sha256}/reconciliation.json"
    )
    loaded = load_market_reconciliation(inputs.layout.root, published.reference)
    replayed = verify_market_reconciliation_replay(
        inputs.layout.root,
        published.reference,
        expected_artifact=published.artifact,
    )
    assert loaded.artifact == published.artifact
    assert replayed.artifact == published.artifact
    assert replayed.reference == published.reference
    assert replayed.path == published.path
    assert replayed.bronze_results == published.bronze_results
    assert replayed.primary_bronze.result.provider == "tushare"
    assert replayed.secondary_bronze.result.provider == "baostock"

    retried = _publish(inputs)
    assert retried.created is False
    assert retried.path == published.path
    assert retried.artifact == published.artifact


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("duplicate", "duplicate JSON key"),
        ("unknown-version", "unknown market reconciliation format_version"),
        ("whitespace", "not canonical JSON"),
        ("coercion", "contract validation failed"),
        ("unknown-field", "contract validation failed"),
        ("float", "floating-point JSON numbers"),
    ],
)
def test_loader_rejects_duplicate_unknown_noncanonical_and_coerced_json(
    tmp_path: Path,
    mutation: str,
    message: str,
) -> None:
    inputs = _inputs(tmp_path)
    published = _publish(inputs)
    payload = canonical_market_reconciliation_bytes(published.artifact)
    raw = json.loads(payload)
    if mutation == "duplicate":
        payload = b'{"format_version":"market-reconciliation.v1",' + payload[1:]
    elif mutation == "unknown-version":
        raw["format_version"] = "market-reconciliation.v2"
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    elif mutation == "whitespace":
        payload = b" " + payload
    elif mutation == "coercion":
        raw["report"]["primary_row_count"] = "2"
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    elif mutation == "unknown-field":
        raw["unexpected"] = "forbidden"
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    else:
        raw["report"]["primary_row_count"] = 2.0
        payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    reference = _write_raw_artifact(inputs, payload)

    with pytest.raises(MarketReconciliationIntegrityError, match=message):
        load_market_reconciliation(inputs.layout.root, reference)


def test_hash_path_symlink_and_no_clobber_fail_closed(tmp_path: Path) -> None:
    hash_inputs = _inputs(tmp_path / "hash")
    hash_published = _publish(hash_inputs)
    hash_published.path.write_bytes(b"tampered")
    with pytest.raises(MarketReconciliationIntegrityError, match="checksum"):
        load_market_reconciliation(hash_inputs.layout.root, hash_published.reference)

    unsafe_reference = ManifestRef.model_construct(
        path="../reconciliation.json",
        sha256=hash_published.reference.sha256,
    )
    with pytest.raises(MarketReconciliationIntegrityError, match="canonical"):
        load_market_reconciliation(hash_inputs.layout.root, unsafe_reference)

    symlink_inputs = _inputs(tmp_path / "symlink")
    outside = tmp_path / "outside"
    outside.mkdir()
    (symlink_inputs.layout.silver / "_metadata").symlink_to(
        outside,
        target_is_directory=True,
    )
    with pytest.raises(MarketReconciliationIntegrityError, match="symbolic link"):
        _publish(symlink_inputs)
    assert tuple(outside.iterdir()) == ()

    conflict_inputs = _inputs(tmp_path / "conflict")
    conflict_published = _publish(conflict_inputs)
    conflict_published.path.write_bytes(b"different immutable bytes")
    with pytest.raises(MarketReconciliationWriteConflictError, match="different bytes"):
        _publish(conflict_inputs)
    assert conflict_published.path.read_bytes() == b"different immutable bytes"


def test_supplied_report_splice_and_expected_context_swap_are_rejected(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path / "source-a", suffix="a")
    other = _inputs(tmp_path / "source-b", suffix="b")

    with pytest.raises(MarketReconciliationIntegrityError, match=r"supplied.*differs"):
        _publish(inputs, supplied_report=other.report)
    assert not _reconciliation_root(inputs.layout).exists()

    published = _publish(inputs)
    wrong_context = published.artifact.model_copy(update={"code_commit": "other-commit"})
    with pytest.raises(MarketReconciliationIntegrityError, match="expected invocation"):
        verify_market_reconciliation_replay(
            inputs.layout.root,
            published.reference,
            expected_artifact=wrong_context,
        )


@pytest.mark.parametrize("attack", ["swapped", "duplicate-run", "cross-dataset"])
def test_source_role_dataset_and_run_attacks_fail_before_artifact_mutation(
    tmp_path: Path,
    attack: str,
) -> None:
    inputs = _inputs(tmp_path)
    primary_run_id = inputs.primary_run_id
    secondary_run_id = inputs.secondary_run_id
    source_runs = inputs.source_runs
    message = "sources must be Tushare primary"
    if attack == "swapped":
        primary_run_id, secondary_run_id = secondary_run_id, primary_run_id
    elif attack == "duplicate-run":
        secondary_run_id = primary_run_id
        message = "run_id values must differ"
    else:
        primary = next(source for source in source_runs if source.run_id == primary_run_id)
        forged_reference = ManifestRef.model_construct(
            path=primary.source_manifest.path.replace(
                "dataset=daily_bar",
                "dataset=daily_indicator",
            ),
            sha256=primary.source_manifest.sha256,
        )
        forged_primary = SourceRunLineage.model_construct(
            run_id=primary.run_id,
            provider=primary.provider,
            request_fingerprint=primary.request_fingerprint,
            source_schema_fingerprint=primary.source_schema_fingerprint,
            source_manifest=forged_reference,
        )
        source_runs = tuple(
            sorted(
                (
                    forged_primary,
                    next(source for source in source_runs if source.run_id == secondary_run_id),
                ),
                key=lambda source: source.sort_key,
            )
        )
        message = "belong to daily_bar"

    with pytest.raises(MarketReconciliationIntegrityError, match=message):
        publish_market_reconciliation(
            layout=inputs.layout,
            created_at=CREATED_AT,
            primary_run_id=primary_run_id,
            secondary_run_id=secondary_run_id,
            source_runs=source_runs,
            scope=inputs.scope,
            supplied_report=inputs.report,
            parent_dataset_version="1" * 64,
            code_commit="commit-fixture",
            config_hash="config-fixture",
        )
    assert not _reconciliation_root(inputs.layout).exists()


def test_red_and_pre_observation_reports_never_create_artifact_directories(
    tmp_path: Path,
) -> None:
    red_inputs = _inputs(tmp_path / "red", outcome="red")
    assert red_inputs.report.status is QualityStatus.RED
    with pytest.raises(MarketReconciliationIntegrityError, match="RED"):
        _publish(red_inputs)
    assert not _reconciliation_root(red_inputs.layout).exists()

    early_inputs = _inputs(tmp_path / "early")
    with pytest.raises(MarketReconciliationIntegrityError, match=r"precedes.*Bronze"):
        _publish(early_inputs, created_at=OBSERVED_AT - timedelta(seconds=1))
    assert not _reconciliation_root(early_inputs.layout).exists()


def test_replay_detects_exact_bronze_tamper(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    published = _publish(inputs)
    published.bronze_results[0].payload_path.write_bytes(b"tampered Bronze payload")

    with pytest.raises(MarketReconciliationIntegrityError, match="Bronze replay failed"):
        verify_market_reconciliation_replay(
            inputs.layout.root,
            published.reference,
            expected_artifact=published.artifact,
        )


def test_artifact_hash_splice_is_rejected_even_at_a_matching_content_path(
    tmp_path: Path,
) -> None:
    inputs = _inputs(tmp_path)
    published = _publish(inputs)
    raw = json.loads(canonical_market_reconciliation_bytes(published.artifact))
    raw["primary_content_sha256"] = raw["secondary_content_sha256"]
    payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    forged_reference = _write_raw_artifact(inputs, payload)

    with pytest.raises(MarketReconciliationIntegrityError, match="top-level bindings"):
        load_market_reconciliation(inputs.layout.root, forged_reference)


def test_hard_link_publish_point_survives_late_fsync_failure_and_retry_converges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    real_fsync_directory = reconciliation_module._fsync_directory

    def fail_after_publish(path: Path) -> None:
        if path.name.startswith("reconciliation_sha256="):
            raise OSError("injected post-link fsync failure")
        real_fsync_directory(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(reconciliation_module, "_fsync_directory", fail_after_publish)
        with pytest.raises(OSError, match="post-link fsync"):
            _publish(inputs)

    published_files = list(_reconciliation_root(inputs.layout).glob("**/reconciliation.json"))
    assert len(published_files) == 1
    assert not list(inputs.layout.staging.glob("market-reconciliation-*.json.tmp"))

    retried = _publish(inputs)
    assert retried.created is False
    assert retried.path == published_files[0].resolve(strict=True)


def test_artifact_contract_rejects_unknown_versions_without_replay(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    published = _publish(inputs)
    raw = json.loads(canonical_market_reconciliation_bytes(published.artifact))
    raw["secondary_normalizer_version"] = "baostock.daily.future.v2"
    payload = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode()
    reference = _write_raw_artifact(inputs, payload)

    with pytest.raises(MarketReconciliationIntegrityError, match="unknown secondary"):
        load_market_reconciliation(inputs.layout.root, reference)

    assert isinstance(published.artifact, MarketReconciliationArtifact)
