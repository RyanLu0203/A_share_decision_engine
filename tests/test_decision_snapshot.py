from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from typing import Literal

import pytest
from pydantic import ValidationError

from ashare_decision_engine.backtest.readiness import (
    BacktestSourceGate,
    assess_decision_snapshot_backtest_readiness,
)
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.decision_snapshot import (
    P3_DATASET_READER_VERSIONS,
    P3_DATASET_RESOLVER_VERSIONS,
    P3_DECISION_INPUT_DATASETS,
    DatasetArtifactBinding,
    DatasetArtifactKind,
    DecisionInputSnapshot,
    ExpectedUniverseBinding,
    ModuleInputStatus,
    ModuleRequirement,
    ModuleState,
    ProjectionScope,
    ProjectionScopeKind,
    ResolvedProjectionBinding,
    SnapshotIntegrityStatus,
    SnapshotReadinessStatus,
    canonical_decision_input_snapshot_bytes,
    create_decision_input_snapshot,
    create_projection_scope,
)
from ashare_decision_engine.data.expected_universe import UniverseCoverageStatus
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange

DECISION_TIME = datetime(2026, 9, 5, 0, 30, tzinfo=UTC)
CREATED_AT = DECISION_TIME + timedelta(minutes=5)
START_DATE = date(2020, 1, 1)
END_DATE = date(2026, 9, 4)
ALL_EXCHANGES = (Exchange.BSE, Exchange.SSE, Exchange.SZSE)
UNIVERSE_HASH = hashlib.sha256(b"expected-universe").hexdigest()


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _scope(dataset: DatasetName, *, universe_hash: str = UNIVERSE_HASH) -> ProjectionScope:
    if dataset in {DatasetName.SECURITY_MASTER, DatasetName.TRADING_CALENDAR}:
        return create_projection_scope(
            kind=ProjectionScopeKind.EXPECTED_UNIVERSE_RECORDS,
            expected_universe_hash=universe_hash,
            exchanges=ALL_EXCHANGES,
        )
    if dataset in {
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.SUSPENSION,
    }:
        return create_projection_scope(
            kind=ProjectionScopeKind.MARKET_HISTORY,
            expected_universe_hash=universe_hash,
            exchanges=ALL_EXCHANGES,
            start_date=START_DATE,
            end_date=END_DATE,
        )
    if dataset in {DatasetName.INDUSTRY_TAXONOMY, DatasetName.INDUSTRY_MEMBERSHIP}:
        return create_projection_scope(
            kind=ProjectionScopeKind.INDUSTRY_CLASSIFICATION,
            expected_universe_hash=universe_hash,
            taxonomy="sw",
            taxonomy_version="sw-2021.v1",
            industry_level=1,
        )
    return create_projection_scope(
        kind=ProjectionScopeKind.SYMBOL_HISTORY,
        expected_universe_hash=universe_hash,
        start_date=START_DATE,
        end_date=END_DATE,
    )


def _binding(
    dataset: DatasetName,
    *,
    artifact_created_at: datetime = DECISION_TIME - timedelta(minutes=1),
    universe_hash: str = UNIVERSE_HASH,
    effective_quality: QualityStatus = QualityStatus.GREEN,
) -> DatasetArtifactBinding:
    dataset_version = _digest(f"dataset-version:{dataset.value}")
    manifest_format: Literal["silver-manifest.v1", "dataset-commit-manifest.v1"]
    is_market = dataset in {
        DatasetName.DAILY_BAR,
        DatasetName.DAILY_INDICATOR,
        DatasetName.ADJUSTMENT_FACTOR,
        DatasetName.SUSPENSION,
    }
    if is_market:
        kind = DatasetArtifactKind.MARKET_DATASET_COMMIT
        manifest_format = "dataset-commit-manifest.v1"
        manifest_sha256 = dataset_version
        manifest_path = (
            f"_metadata/dataset={dataset.value}/commits/"
            f"dataset_version={dataset_version}/manifest.json"
        )
    else:
        kind = DatasetArtifactKind.SILVER_MANIFEST
        manifest_format = "silver-manifest.v1"
        manifest_sha256 = _digest(f"manifest:{dataset.value}")
        manifest_path = f"dataset={dataset.value}/version={dataset_version}/manifest.json"
    return DatasetArtifactBinding(
        dataset=dataset,
        artifact_kind=kind,
        manifest_format_version=manifest_format,
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha256,
        dataset_version=dataset_version,
        schema_version=f"{dataset.value}.v1",
        reader_version=P3_DATASET_READER_VERSIONS[dataset],
        artifact_created_at=artifact_created_at,
        effective_quality=effective_quality,
        projection=ResolvedProjectionBinding(
            decision_time=DECISION_TIME,
            resolver_version=P3_DATASET_RESOLVER_VERSIONS[dataset],
            scope=_scope(dataset, universe_hash=universe_hash),
            projected_row_count=1,
            projected_content_sha256=_digest(f"projection:{dataset.value}"),
        ),
    )


def _bindings() -> tuple[DatasetArtifactBinding, ...]:
    return tuple(_binding(dataset) for dataset in P3_DECISION_INPUT_DATASETS)


def _universe(bindings: tuple[DatasetArtifactBinding, ...]) -> ExpectedUniverseBinding:
    by_dataset = {binding.dataset: binding for binding in bindings}
    artifact_sha256 = _digest("expected-universe-artifact")
    security = by_dataset[DatasetName.SECURITY_MASTER]
    calendar = by_dataset[DatasetName.TRADING_CALENDAR]
    return ExpectedUniverseBinding(
        artifact_path=(
            "_metadata/expected-universe/snapshots/"
            f"snapshot_sha256={artifact_sha256}/snapshot.json"
        ),
        artifact_sha256=artifact_sha256,
        universe_hash=UNIVERSE_HASH,
        decision_time=DECISION_TIME,
        universe_count=2,
        coverage_status=UniverseCoverageStatus.DEGRADED,
        warning_codes=("EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE:BSE",),
        requested_exchanges=ALL_EXCHANGES,
        covered_exchanges=(Exchange.SSE, Exchange.SZSE),
        unsupported_exchanges=(Exchange.BSE,),
        security_master_version=security.dataset_version,
        security_master_manifest_path=security.manifest_path,
        security_master_manifest_sha256=security.manifest_sha256,
        calendar_version=calendar.dataset_version,
        calendar_manifest_path=calendar.manifest_path,
        calendar_manifest_sha256=calendar.manifest_sha256,
    )


def _modules(
    *,
    market_rule_status: ModuleInputStatus = ModuleInputStatus.DISABLED,
) -> tuple[ModuleState, ...]:
    required = (
        ModuleState(
            module="announcements",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.ANNOUNCEMENT,),
        ),
        ModuleState(
            module="corporate_actions",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.CORPORATE_ACTION,),
        ),
        ModuleState(
            module="fundamentals",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.FUNDAMENTAL_PIT,),
        ),
        ModuleState(
            module="industry",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.INDUSTRY_MEMBERSHIP, DatasetName.INDUSTRY_TAXONOMY),
        ),
        ModuleState(
            module="legal_universe",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(DatasetName.SECURITY_MASTER, DatasetName.TRADING_CALENDAR),
        ),
        ModuleState(
            module="market_data",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.ENABLED,
            input_datasets=(
                DatasetName.ADJUSTMENT_FACTOR,
                DatasetName.DAILY_BAR,
                DatasetName.DAILY_INDICATOR,
                DatasetName.SUSPENSION,
            ),
        ),
    )
    optional = (
        ModuleState(
            module="market_rule",
            requirement=ModuleRequirement.OPTIONAL,
            status=market_rule_status,
            input_datasets=(DatasetName.MARKET_RULE,),
            reason_code=(
                "STALE_INPUT"
                if market_rule_status is ModuleInputStatus.DEGRADED
                else "CONTRACT_NOT_IMPLEMENTED"
            ),
            reason=(
                "The available market-rule input is stale."
                if market_rule_status is ModuleInputStatus.DEGRADED
                else "The market-rule snapshot contract is not implemented."
            ),
        ),
        ModuleState(
            module="security_trading_event",
            requirement=ModuleRequirement.OPTIONAL,
            status=ModuleInputStatus.DISABLED,
            input_datasets=(DatasetName.SECURITY_TRADING_EVENT,),
            reason_code="CONTRACT_NOT_IMPLEMENTED",
            reason="The security-event snapshot contract is not implemented.",
        ),
    )
    return tuple(sorted(required + optional, key=lambda state: state.module))


def _snapshot(
    *,
    bindings: tuple[DatasetArtifactBinding, ...] | None = None,
    modules: tuple[ModuleState, ...] | None = None,
    created_at: datetime = CREATED_AT,
) -> DecisionInputSnapshot:
    values = _bindings() if bindings is None else bindings
    return create_decision_input_snapshot(
        decision_time=DECISION_TIME,
        created_at=created_at,
        code_version="git.abc123",
        config_version="decision-config.v1",
        config_sha256=_digest("config"),
        expected_universe=_universe(values),
        datasets=reversed(values),
        module_states=reversed(_modules() if modules is None else modules),
    )


def test_snapshot_is_canonical_content_addressed_and_explicitly_degraded() -> None:
    snapshot = _snapshot()
    payload = canonical_decision_input_snapshot_bytes(snapshot)

    assert tuple(binding.dataset for binding in snapshot.datasets) == P3_DECISION_INPUT_DATASETS
    assert tuple(state.module for state in snapshot.module_states) == tuple(
        sorted(state.module for state in _modules())
    )
    assert snapshot.snapshot_id == snapshot.content_hash
    assert snapshot.integrity_status is SnapshotIntegrityStatus.GREEN
    assert snapshot.readiness_status is SnapshotReadinessStatus.DEGRADED
    assert snapshot.history_coverage_attested is False
    assert "HISTORY_COVERAGE_UNATTESTED" in snapshot.readiness_warning_codes
    assert "EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE:BSE" in snapshot.readiness_warning_codes
    assert json.loads(payload)["snapshot_id"] == snapshot.snapshot_id
    assert not payload.endswith(b"\n")

    with pytest.raises(ValidationError, match="frozen"):
        snapshot.code_version = "changed"


def test_p3_snapshot_cannot_be_promoted_to_trusted_historical_backtest_input() -> None:
    gate = assess_decision_snapshot_backtest_readiness(_snapshot())

    assert gate.trusted_real_history_ready is False
    assert gate.readiness.value == "RESEARCH_ONLY_DEGRADED"
    assert gate.blockers == tuple(sorted(gate.blockers))
    assert "HISTORY_COVERAGE_UNATTESTED" in gate.blockers
    assert "MARKET_RULE_INPUT_NOT_BOUND" in gate.blockers
    assert "SECURITY_TRADING_EVENT_INPUT_NOT_BOUND" in gate.blockers
    assert "CORPORATE_ACTION_ACCOUNTING_UNRECONCILED" in gate.blockers

    payload = gate.model_dump(mode="python")
    payload["gate_id"] = "0" * 64
    with pytest.raises(ValidationError, match="gate_id"):
        BacktestSourceGate.model_validate(payload)


def test_factory_is_deterministic_across_input_order() -> None:
    bindings = _bindings()
    modules = _modules()
    first = _snapshot(bindings=bindings, modules=modules)
    second = create_decision_input_snapshot(
        decision_time=DECISION_TIME,
        created_at=CREATED_AT,
        code_version="git.abc123",
        config_version="decision-config.v1",
        config_sha256=_digest("config"),
        expected_universe=_universe(bindings),
        datasets=bindings,
        module_states=modules,
    )

    assert first == second
    assert first.snapshot_id == second.snapshot_id
    assert canonical_decision_input_snapshot_bytes(first) == (
        canonical_decision_input_snapshot_bytes(second)
    )
    assert DecisionInputSnapshot.model_validate_json(
        canonical_decision_input_snapshot_bytes(first),
        strict=True,
    ) == first


def test_projection_scope_is_deterministic_and_rejects_tampering() -> None:
    first = create_projection_scope(
        kind=ProjectionScopeKind.MARKET_HISTORY,
        expected_universe_hash=UNIVERSE_HASH,
        exchanges=reversed(ALL_EXCHANGES),
        start_date=START_DATE,
        end_date=END_DATE,
    )
    second = _scope(DatasetName.DAILY_BAR)
    assert first == second

    payload = second.model_dump(mode="python")
    payload["scope_sha256"] = "0" * 64
    with pytest.raises(ValidationError, match="scope_sha256"):
        ProjectionScope.model_validate(payload, strict=True)


@pytest.mark.parametrize(
    ("kind", "kwargs"),
    (
        (ProjectionScopeKind.MARKET_HISTORY, {}),
        (
            ProjectionScopeKind.SYMBOL_HISTORY,
            {"start_date": START_DATE},
        ),
        (
            ProjectionScopeKind.INDUSTRY_CLASSIFICATION,
            {"taxonomy": "sw", "taxonomy_version": "v1"},
        ),
    ),
)
def test_projection_scope_rejects_incomplete_shapes(
    kind: ProjectionScopeKind,
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValidationError, match="closed kind"):
        create_projection_scope(
            kind=kind,
            expected_universe_hash=UNIVERSE_HASH,
            **kwargs,  # type: ignore[arg-type]
        )


def test_duplicate_dataset_and_module_inputs_fail_before_hashing() -> None:
    bindings = _bindings()
    modules = _modules()
    with pytest.raises(ValueError, match="duplicate datasets"):
        create_decision_input_snapshot(
            decision_time=DECISION_TIME,
            created_at=CREATED_AT,
            code_version="git.abc123",
            config_version="decision-config.v1",
            config_sha256=_digest("config"),
            expected_universe=_universe(bindings),
            datasets=(*bindings, bindings[0]),
            module_states=modules,
        )
    with pytest.raises(ValueError, match="duplicate modules"):
        create_decision_input_snapshot(
            decision_time=DECISION_TIME,
            created_at=CREATED_AT,
            code_version="git.abc123",
            config_version="decision-config.v1",
            config_sha256=_digest("config"),
            expected_universe=_universe(bindings),
            datasets=bindings,
            module_states=(*modules, modules[0]),
        )


def test_missing_or_extra_dataset_binding_fails_closed() -> None:
    bindings = _bindings()
    missing_announcement = tuple(
        binding for binding in bindings if binding.dataset is not DatasetName.ANNOUNCEMENT
    )
    with pytest.raises(ValidationError, match="exact P3 input profile"):
        _snapshot(bindings=missing_announcement)

    extra_version = _digest("dataset-version:market-rule")
    extra = DatasetArtifactBinding(
        dataset=DatasetName.MARKET_RULE,
        artifact_kind=DatasetArtifactKind.SILVER_MANIFEST,
        manifest_format_version="silver-manifest.v1",
        manifest_path=f"dataset=market_rule/version={extra_version}/manifest.json",
        manifest_sha256=_digest("manifest:market-rule"),
        dataset_version=extra_version,
        schema_version="market_rule.v1",
        reader_version="decision-snapshot.market-rule.reader.v1",
        artifact_created_at=DECISION_TIME - timedelta(minutes=1),
        effective_quality=QualityStatus.GREEN,
        projection=ResolvedProjectionBinding(
            decision_time=DECISION_TIME,
            resolver_version="decision-snapshot.market-rule.resolver.v1",
            scope=create_projection_scope(
                kind=ProjectionScopeKind.SYMBOL_HISTORY,
                expected_universe_hash=UNIVERSE_HASH,
                start_date=START_DATE,
                end_date=END_DATE,
            ),
            projected_row_count=0,
            projected_content_sha256=_digest("projection:market-rule"),
        ),
    )
    with pytest.raises(ValidationError, match="exact P3 input profile"):
        _snapshot(bindings=(*bindings, extra))


def test_direct_noncanonical_dataset_or_module_order_is_rejected() -> None:
    snapshot = _snapshot()
    dataset_payload = snapshot.model_dump(mode="python")
    dataset_payload["datasets"] = tuple(reversed(snapshot.datasets))
    with pytest.raises(ValidationError, match="sorted and dataset-unique"):
        DecisionInputSnapshot.model_validate(dataset_payload, strict=True)

    module_payload = snapshot.model_dump(mode="python")
    module_payload["module_states"] = tuple(reversed(snapshot.module_states))
    with pytest.raises(ValidationError, match="sorted and module-unique"):
        DecisionInputSnapshot.model_validate(module_payload, strict=True)


@pytest.mark.parametrize(
    "bad_path",
    (
        "../dataset=security_master/manifest.json",
        "/tmp/manifest.json",
        "dataset=security_master\\version=x\\manifest.json",
        "dataset=security_master/version=latest/manifest.json",
        "dataset=security_master//manifest.json",
    ),
)
def test_manifest_paths_reject_escape_and_mutable_latest_pointers(bad_path: str) -> None:
    payload = _binding(DatasetName.SECURITY_MASTER).model_dump(mode="python")
    payload["manifest_path"] = bad_path
    with pytest.raises(ValidationError, match="path"):
        DatasetArtifactBinding.model_validate(payload, strict=True)


def test_market_commit_requires_exact_hash_and_format_identity() -> None:
    binding = _binding(DatasetName.DAILY_BAR)
    payload = binding.model_dump(mode="python")
    payload["manifest_sha256"] = _digest("different-manifest")
    with pytest.raises(ValidationError, match="must equal its dataset_version"):
        DatasetArtifactBinding.model_validate(payload, strict=True)

    payload = binding.model_dump(mode="python")
    payload["manifest_format_version"] = "silver-manifest.v1"
    with pytest.raises(ValidationError, match="requires dataset-commit-manifest"):
        DatasetArtifactBinding.model_validate(payload, strict=True)


def test_future_artifact_and_future_decision_are_rejected() -> None:
    bindings = list(_bindings())
    bindings[0] = bindings[0].model_copy(
        update={"artifact_created_at": DECISION_TIME + timedelta(microseconds=1)}
    )
    with pytest.raises(ValidationError, match="created after decision_time"):
        _snapshot(bindings=tuple(bindings))

    with pytest.raises(ValidationError, match="later than snapshot created_at"):
        _snapshot(created_at=DECISION_TIME - timedelta(microseconds=1))


def test_every_projection_uses_same_cutoff_and_expected_universe() -> None:
    bindings = list(_bindings())
    first = bindings[0]
    bindings[0] = first.model_copy(
        update={
            "projection": first.projection.model_copy(
                update={"decision_time": DECISION_TIME - timedelta(seconds=1)}
            )
        }
    )
    with pytest.raises(ValidationError, match="different decision_time"):
        _snapshot(bindings=tuple(bindings))

    bindings = list(_bindings())
    event = next(
        binding for binding in bindings if binding.dataset is DatasetName.ANNOUNCEMENT
    )
    wrong_scope = _scope(DatasetName.ANNOUNCEMENT, universe_hash=_digest("wrong-universe"))
    index = bindings.index(event)
    bindings[index] = event.model_copy(
        update={"projection": event.projection.model_copy(update={"scope": wrong_scope})}
    )
    with pytest.raises(ValidationError, match="wrong universe binding"):
        _snapshot(bindings=tuple(bindings))


@pytest.mark.parametrize(
    "changed_dataset",
    (
        DatasetName.DAILY_INDICATOR,
        DatasetName.INDUSTRY_MEMBERSHIP,
        DatasetName.ANNOUNCEMENT,
    ),
)
def test_projection_families_require_one_exact_shared_scope(
    changed_dataset: DatasetName,
) -> None:
    bindings = list(_bindings())
    original = next(binding for binding in bindings if binding.dataset is changed_dataset)
    changed_scope = create_projection_scope(
        kind=original.projection.scope.kind,
        expected_universe_hash=UNIVERSE_HASH,
        exchanges=original.projection.scope.exchanges,
        start_date=(
            date(2021, 1, 1)
            if original.projection.scope.start_date is not None
            else None
        ),
        end_date=original.projection.scope.end_date,
        taxonomy=original.projection.scope.taxonomy,
        taxonomy_version=(
            "sw-2024.v1"
            if original.projection.scope.taxonomy_version is not None
            else None
        ),
        industry_level=original.projection.scope.industry_level,
    )
    index = bindings.index(original)
    bindings[index] = original.model_copy(
        update={
            "projection": original.projection.model_copy(update={"scope": changed_scope})
        }
    )
    with pytest.raises(ValidationError, match="exact shared projection scope"):
        _snapshot(bindings=tuple(bindings))


def test_projection_end_date_cannot_exceed_shanghai_decision_date() -> None:
    bindings = list(_bindings())
    original = next(
        binding for binding in bindings if binding.dataset is DatasetName.FUNDAMENTAL_PIT
    )
    future_scope = create_projection_scope(
        kind=ProjectionScopeKind.SYMBOL_HISTORY,
        expected_universe_hash=UNIVERSE_HASH,
        start_date=START_DATE,
        end_date=date(2026, 9, 6),
    )
    index = bindings.index(original)
    bindings[index] = original.model_copy(
        update={
            "projection": original.projection.model_copy(update={"scope": future_scope})
        }
    )
    with pytest.raises(ValidationError, match="Shanghai decision date"):
        _snapshot(bindings=tuple(bindings))


def test_universe_source_refs_must_match_top_level_dataset_bindings() -> None:
    bindings = _bindings()
    universe = _universe(bindings).model_copy(
        update={"security_master_manifest_sha256": _digest("wrong-source-ref")}
    )
    with pytest.raises(ValidationError, match="source ref does not match"):
        create_decision_input_snapshot(
            decision_time=DECISION_TIME,
            created_at=CREATED_AT,
            code_version="git.abc123",
            config_version="decision-config.v1",
            config_sha256=_digest("config"),
            expected_universe=universe,
            datasets=bindings,
            module_states=_modules(),
        )


def test_reader_and_resolver_versions_are_closed() -> None:
    bindings = list(_bindings())
    original = bindings[0]
    bindings[0] = original.model_copy(update={"reader_version": "reader.future.v2"})
    with pytest.raises(ValidationError, match="reader_version"):
        _snapshot(bindings=tuple(bindings))

    bindings = list(_bindings())
    original = bindings[0]
    bindings[0] = original.model_copy(
        update={
            "projection": original.projection.model_copy(
                update={"resolver_version": "resolver.future.v2"}
            )
        }
    )
    with pytest.raises(ValidationError, match="resolver_version"):
        _snapshot(bindings=tuple(bindings))


def test_module_profile_cannot_omit_core_or_enable_unimplemented_inputs() -> None:
    modules = _modules()
    with pytest.raises(ValidationError, match="at least 8 items"):
        _snapshot(modules=modules[1:])

    market_rule = next(state for state in modules if state.module == "market_rule")
    enabled = market_rule.model_copy(
        update={
            "status": ModuleInputStatus.ENABLED,
            "reason_code": None,
            "reason": None,
        }
    )
    changed = tuple(enabled if state.module == "market_rule" else state for state in modules)
    with pytest.raises(ValidationError, match="must explicitly remain optional"):
        _snapshot(modules=changed)


def test_required_stale_module_fails_but_optional_stale_state_is_preserved() -> None:
    with pytest.raises(ValidationError, match="required module cannot be degraded"):
        ModuleState(
            module="fundamentals",
            requirement=ModuleRequirement.REQUIRED,
            status=ModuleInputStatus.DEGRADED,
            input_datasets=(DatasetName.FUNDAMENTAL_PIT,),
            reason_code="STALE_INPUT",
            reason="The input is stale.",
        )

    snapshot = _snapshot(modules=_modules(market_rule_status=ModuleInputStatus.DEGRADED))
    assert "MODULE_DEGRADED:market_rule:STALE_INPUT" in snapshot.readiness_warning_codes
    assert snapshot.readiness_status is SnapshotReadinessStatus.DEGRADED


def test_manifest_amber_degrades_readiness_without_claiming_integrity_failure() -> None:
    bindings = list(_bindings())
    original = bindings[0]
    bindings[0] = _binding(original.dataset, effective_quality=QualityStatus.AMBER)
    snapshot = _snapshot(bindings=tuple(bindings))

    assert snapshot.integrity_status is SnapshotIntegrityStatus.GREEN
    assert f"DATASET_QUALITY_AMBER:{original.dataset.value}" in (
        snapshot.readiness_warning_codes
    )


def test_red_effective_dataset_is_never_bindable() -> None:
    with pytest.raises(ValidationError, match="RED effective dataset"):
        _binding(DatasetName.ANNOUNCEMENT, effective_quality=QualityStatus.RED)


def test_hash_readiness_and_unknown_output_tampering_fail() -> None:
    snapshot = _snapshot()
    unchecked = snapshot.model_copy(update={"code_version": "git.tampered"})
    with pytest.raises(ValueError, match="integrity failed"):
        unchecked.require_integrity()
    with pytest.raises(ValueError, match="integrity failed"):
        canonical_decision_input_snapshot_bytes(unchecked)

    payload = snapshot.model_dump(mode="python")
    payload["readiness_warning_codes"] = ()
    payload["readiness_status"] = SnapshotReadinessStatus.READY
    with pytest.raises(ValidationError, match="readiness_warning_codes"):
        DecisionInputSnapshot.model_validate(payload, strict=True)

    payload = snapshot.model_dump(mode="python")
    payload["model_output"] = {"score": 1}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DecisionInputSnapshot.model_validate(payload, strict=True)


def test_content_and_config_changes_produce_distinct_snapshot_ids() -> None:
    first = _snapshot()
    bindings = list(_bindings())
    original = bindings[-1]
    bindings[-1] = original.model_copy(
        update={
            "projection": original.projection.model_copy(
                update={"projected_content_sha256": _digest("changed-projection")}
            )
        }
    )
    changed_projection = _snapshot(bindings=tuple(bindings))
    changed_config = create_decision_input_snapshot(
        decision_time=DECISION_TIME,
        created_at=CREATED_AT,
        code_version="git.abc123",
        config_version="decision-config.v2",
        config_sha256=_digest("config-v2"),
        expected_universe=_universe(_bindings()),
        datasets=_bindings(),
        module_states=_modules(),
    )

    assert len({first.snapshot_id, changed_projection.snapshot_id, changed_config.snapshot_id}) == 3
