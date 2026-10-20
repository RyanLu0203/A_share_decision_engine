"""Immutable P9 daily decision bundles and hash-first offline loading."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.decision.daily_pipeline import RulesOnlyDailyDecision
from ashare_decision_engine.decision.portfolio import PortfolioDecisionResult
from ashare_decision_engine.orchestration.contracts import (
    ArtifactFile,
    DailyRunMode,
    DailyRunRequest,
    DailyRunStatus,
    DailyStage,
    DailyStageSummary,
    FailureCategory,
    OperationalHealth,
    StageStatus,
    canonical_model_bytes,
    daily_run_id,
)
from ashare_decision_engine.reporting.daily import (
    DailyDecisionReport,
    render_daily_report_markdown,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    resolve_existing_root,
    resolve_snapshot_candidate,
    strict_json_object,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

DAILY_DECISION_MANIFEST_FORMAT_VERSION: Literal["daily-decision-manifest.v1"] = (
    "daily-decision-manifest.v1"
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
VersionIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"),
]
NonEmptyText = Annotated[str, Field(min_length=1, max_length=512)]


class DailyDecisionStorageError(ValueError):
    """Base error for immutable daily decision storage."""


class DailyDecisionIntegrityError(DailyDecisionStorageError):
    """Raised when a stored daily bundle fails hash-first verification."""


class DailyDecisionWriteConflictError(DailyDecisionStorageError):
    """Raised when an immutable daily target already contains other bytes."""


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


class DailyDecisionSnapshotManifest(_StrictFrozenModel):
    """Commit-point manifest for one complete or explicit RED daily run."""

    format_version: Literal["daily-decision-manifest.v1"] = DAILY_DECISION_MANIFEST_FORMAT_VERSION
    snapshot_id: Sha256
    run_id: Sha256
    request_sha256: Sha256
    decision_time: datetime
    portfolio_id: VersionIdentifier
    mode: DailyRunMode
    code_version: VersionIdentifier
    config_sha256: Sha256
    status: DailyRunStatus
    operational_health: OperationalHealth
    decision_readiness: Literal["RESEARCH_ONLY_DEGRADED", "UNAVAILABLE"]
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False
    failure_category: FailureCategory
    decision_snapshot_reference: ManifestRef
    previous_decision_snapshot_reference: ManifestRef | None
    decision_input_snapshot_id: Sha256 | None
    market_sector_baseline_id: Sha256 | None
    stock_discovery_baseline_id: Sha256 | None
    portfolio_risk_id: Sha256 | None
    portfolio_snapshot_id: Sha256
    portfolio_decision_id: Sha256 | None
    stages: tuple[DailyStageSummary, ...]
    warnings: tuple[NonEmptyText, ...]
    files: tuple[ArtifactFile, ...]
    review_status: Literal["UNASSESSED_P6_CLOCK_MISMATCH"] = "UNASSESSED_P6_CLOCK_MISMATCH"

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("decision_time must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("warnings")
    @classmethod
    def validate_warnings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("manifest warnings must be sorted and unique")
        return value

    @field_validator("files")
    @classmethod
    def validate_files(cls, value: tuple[ArtifactFile, ...]) -> tuple[ArtifactFile, ...]:
        paths = tuple(item.path for item in value)
        if paths != tuple(sorted(set(paths))):
            raise ValueError("manifest files must be path-sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        if tuple(item.stage for item in self.stages) != tuple(DailyStage):
            raise ValueError("manifest must contain every stage exactly once in P9 order")
        eod_stage = self.stages[0]
        if eod_stage.status is not StageStatus.DEFERRED or eod_stage.attempt_count != 0:
            raise ValueError("P9 v1 manifest requires EOD ingestion to be deferred")
        ids = (
            self.decision_input_snapshot_id,
            self.market_sector_baseline_id,
            self.stock_discovery_baseline_id,
            self.portfolio_risk_id,
            self.portfolio_decision_id,
        )
        complete = self.status is DailyRunStatus.COMPLETED
        if complete:
            if any(value is None for value in ids):
                raise ValueError("completed manifest requires the complete P3-to-P8 identity")
            if (
                self.operational_health is OperationalHealth.RED
                or self.failure_category is not FailureCategory.NONE
                or self.decision_readiness != "RESEARCH_ONLY_DEGRADED"
            ):
                raise ValueError("completed manifest has inconsistent readiness")
        elif (
            any(value is not None for value in ids)
            or self.operational_health is not OperationalHealth.RED
            or self.failure_category is FailureCategory.NONE
            or self.decision_readiness != "UNAVAILABLE"
        ):
            raise ValueError("failed manifest must be RED without a partial decision")
        required_paths = {"report.json", "report.md", "request.json"}
        if complete:
            required_paths.add("decision.json")
        if {item.path for item in self.files} != required_paths:
            raise ValueError("manifest file closure differs from run status")
        if self.snapshot_id != _manifest_snapshot_id(self):
            raise ValueError("snapshot_id does not match daily manifest content")
        return self


@dataclass(frozen=True, slots=True)
class PublishedDailyDecisionSnapshot:
    manifest: DailyDecisionSnapshotManifest
    reference: ManifestRef
    path: Path
    created: bool


@dataclass(frozen=True, slots=True)
class LoadedDailyDecisionSnapshot:
    """Hash-validated bytes; P8 provenance is established only by replay."""

    manifest: DailyDecisionSnapshotManifest
    reference: ManifestRef
    path: Path
    request: DailyRunRequest
    report: DailyDecisionReport
    stored_decision: PortfolioDecisionResult | None
    file_bytes: tuple[tuple[str, bytes], ...]


def publish_daily_decision_snapshot(
    *,
    layout: LakeLayout,
    request: DailyRunRequest,
    report: DailyDecisionReport,
    config_sha256: str,
    decision: RulesOnlyDailyDecision | None,
) -> PublishedDailyDecisionSnapshot:
    """Publish deterministic child bytes, then commit with one immutable manifest."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if type(request) is not DailyRunRequest:
        raise TypeError("request must be a DailyRunRequest")
    if type(report) is not DailyDecisionReport:
        raise TypeError("report must be a DailyDecisionReport")
    try:
        request = DailyRunRequest.model_validate(
            request.model_dump(mode="python"),
            strict=True,
        )
        report = DailyDecisionReport.model_validate(
            report.model_dump(mode="python"),
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise DailyDecisionIntegrityError(
            "daily request or report failed strict revalidation"
        ) from error
    run_id = daily_run_id(request, config_sha256=config_sha256)
    if (
        report.run_id != run_id
        or report.decision_time != request.decision_time
        or report.mode is not request.mode
    ):
        raise DailyDecisionIntegrityError("report does not bind the exact daily request")
    if (decision is None) != (report.status is DailyRunStatus.FAILED):
        raise DailyDecisionIntegrityError("report status and decision presence disagree")

    payloads: dict[str, bytes] = {
        "request.json": canonical_model_bytes(request),
        "report.json": canonical_model_bytes(report),
        "report.md": render_daily_report_markdown(report),
    }
    lineage = report.lineage
    if decision is not None:
        try:
            decision.require_integrity(layout)
        except (OSError, TypeError, ValueError) as error:
            raise DailyDecisionIntegrityError(
                "daily decision failed factory and storage attestation"
            ) from error
        if lineage is None or decision.portfolio.decision_id != lineage.portfolio_decision_id:
            raise DailyDecisionIntegrityError("report differs from the P8 decision")
        payloads["decision.json"] = canonical_model_bytes(decision.portfolio)

    files = tuple(
        ArtifactFile(
            path=path,  # type: ignore[arg-type]
            sha256=sha256_bytes(payload),
            size_bytes=len(payload),
        )
        for path, payload in sorted(payloads.items())
    )
    fields: dict[str, object] = {
        "format_version": DAILY_DECISION_MANIFEST_FORMAT_VERSION,
        "run_id": run_id,
        "request_sha256": request.request_sha256,
        "decision_time": request.decision_time,
        "portfolio_id": request.portfolio.portfolio_id,
        "mode": request.mode,
        "code_version": request.code_version,
        "config_sha256": config_sha256,
        "status": report.status,
        "operational_health": report.operational_health,
        "decision_readiness": report.decision_readiness,
        "actionable": False,
        "execution_authorized": False,
        "failure_category": report.failure_category,
        "decision_snapshot_reference": request.decision_snapshot_reference,
        "previous_decision_snapshot_reference": (request.previous_decision_snapshot_reference),
        "decision_input_snapshot_id": (
            None if lineage is None else lineage.decision_input_snapshot_id
        ),
        "market_sector_baseline_id": (
            None if lineage is None else lineage.market_sector_baseline_id
        ),
        "stock_discovery_baseline_id": (
            None if lineage is None else lineage.stock_discovery_baseline_id
        ),
        "portfolio_risk_id": None if lineage is None else lineage.portfolio_risk_id,
        "portfolio_snapshot_id": request.portfolio.snapshot_id,
        "portfolio_decision_id": (None if lineage is None else lineage.portfolio_decision_id),
        "stages": report.stages,
        "warnings": report.warnings,
        "files": files,
        "review_status": report.review_status,
    }
    snapshot_id = _content_hash(
        DAILY_DECISION_MANIFEST_FORMAT_VERSION,
        _jsonable(fields),
    )
    try:
        manifest = DailyDecisionSnapshotManifest.model_validate(
            {"snapshot_id": snapshot_id, **fields},
            strict=True,
        )
    except (ValidationError, TypeError, ValueError) as error:
        raise DailyDecisionIntegrityError("daily manifest construction failed") from error
    manifest_bytes = canonical_model_bytes(manifest)
    reference = _daily_manifest_reference(manifest, manifest_bytes)
    root = resolve_existing_root(layout.root)
    target = resolve_snapshot_candidate(root, reference)
    try:
        for path, payload in sorted(payloads.items()):
            publish_immutable_bytes(
                root=root,
                target=target.parent / path,
                payload=payload,
            )
        created = publish_immutable_bytes(
            root=root,
            target=target,
            payload=manifest_bytes,
        )
        _publish_report_copies(
            root=root,
            manifest=manifest,
            report_json=payloads["report.json"],
            report_markdown=payloads["report.md"],
        )
    except (OSError, ValueError) as error:
        raise DailyDecisionWriteConflictError(
            "daily decision bundle could not be published immutably"
        ) from error
    loaded = load_daily_decision_snapshot(layout, reference)
    if loaded.manifest != manifest:
        raise DailyDecisionIntegrityError("published daily manifest failed exact reload")
    return PublishedDailyDecisionSnapshot(
        manifest=manifest,
        reference=reference,
        path=target,
        created=created,
    )


def load_daily_decision_snapshot(
    layout: LakeLayout,
    reference: ManifestRef,
) -> LoadedDailyDecisionSnapshot:
    """Hash-first load and validate every byte without granting a P8 factory seal."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    try:
        root = resolve_existing_root(layout.root)
        target = resolve_snapshot_candidate(root, reference)
        resolved_path, manifest_bytes = read_regular_file_without_symlinks(target)
        if sha256_bytes(manifest_bytes) != reference.sha256:
            raise DailyDecisionIntegrityError("daily manifest hash differs from reference")
        manifest = _load_canonical_model_json(
            DailyDecisionSnapshotManifest,
            manifest_bytes,
            subject="daily manifest",
        )
        _require_manifest_path(reference, manifest)

        file_payloads: dict[str, bytes] = {}
        for item in manifest.files:
            _, payload = read_regular_file_without_symlinks(target.parent / item.path)
            if len(payload) != item.size_bytes or sha256_bytes(payload) != item.sha256:
                raise DailyDecisionIntegrityError(
                    f"daily child artifact differs from manifest: {item.path}"
                )
            file_payloads[item.path] = payload

        request = _load_canonical_model_json(
            DailyRunRequest,
            file_payloads["request.json"],
            subject="request.json",
        )
        report = _load_canonical_model_json(
            DailyDecisionReport,
            file_payloads["report.json"],
            subject="report.json",
        )
        if render_daily_report_markdown(report) != file_payloads["report.md"]:
            raise DailyDecisionIntegrityError("stored Markdown report is not reproducible")

        stored_decision = None
        if "decision.json" in file_payloads:
            stored_decision = _load_canonical_model_json(
                PortfolioDecisionResult,
                file_payloads["decision.json"],
                subject="decision.json",
            )

        _require_loaded_links(
            manifest=manifest,
            request=request,
            report=report,
            decision=stored_decision,
        )
    except DailyDecisionStorageError:
        raise
    except (OSError, ValidationError, TypeError, ValueError) as error:
        raise DailyDecisionIntegrityError(
            "daily decision bundle failed hash-first validation"
        ) from error
    return LoadedDailyDecisionSnapshot(
        manifest=manifest,
        reference=reference,
        path=resolved_path,
        request=request,
        report=report,
        stored_decision=stored_decision,
        file_bytes=tuple(sorted(file_payloads.items())),
    )


def _require_loaded_links(
    *,
    manifest: DailyDecisionSnapshotManifest,
    request: DailyRunRequest,
    report: DailyDecisionReport,
    decision: PortfolioDecisionResult | None,
) -> None:
    if (
        request.request_sha256 != manifest.request_sha256
        or request.decision_time != manifest.decision_time
        or request.mode is not manifest.mode
        or request.code_version != manifest.code_version
        or request.portfolio.portfolio_id != manifest.portfolio_id
        or request.portfolio.snapshot_id != manifest.portfolio_snapshot_id
        or request.decision_snapshot_reference != manifest.decision_snapshot_reference
        or request.previous_decision_snapshot_reference
        != manifest.previous_decision_snapshot_reference
    ):
        raise DailyDecisionIntegrityError("daily request differs from its manifest")
    expected_run_id = daily_run_id(request, config_sha256=manifest.config_sha256)
    if manifest.run_id != expected_run_id or report.run_id != expected_run_id:
        raise DailyDecisionIntegrityError("logical run ID differs across the bundle")
    if (
        report.status is not manifest.status
        or report.decision_time != manifest.decision_time
        or report.mode is not manifest.mode
        or report.operational_health is not manifest.operational_health
        or report.decision_readiness != manifest.decision_readiness
        or report.failure_category is not manifest.failure_category
        or report.stages != manifest.stages
        or report.warnings != manifest.warnings
        or report.review_status != manifest.review_status
    ):
        raise DailyDecisionIntegrityError("report state differs from daily manifest")
    if decision is None:
        if manifest.portfolio_decision_id is not None or report.lineage is not None:
            raise DailyDecisionIntegrityError("failed bundle contains partial decision lineage")
    elif (
        decision.decision_id != manifest.portfolio_decision_id
        or report.lineage is None
        or decision.decision_id != report.lineage.portfolio_decision_id
        or report.lineage.decision_input_snapshot_id != manifest.decision_input_snapshot_id
        or report.lineage.market_sector_baseline_id != manifest.market_sector_baseline_id
        or report.lineage.stock_discovery_baseline_id != manifest.stock_discovery_baseline_id
        or report.lineage.portfolio_risk_id != manifest.portfolio_risk_id
        or report.lineage.portfolio_snapshot_id != manifest.portfolio_snapshot_id
        or decision.lineage.decision_snapshot_id != manifest.decision_input_snapshot_id
        or decision.lineage.market_sector_baseline_id != manifest.market_sector_baseline_id
        or decision.lineage.stock_discovery_baseline_id != manifest.stock_discovery_baseline_id
        or decision.lineage.portfolio_risk_id != manifest.portfolio_risk_id
        or decision.lineage.portfolio_snapshot_id != manifest.portfolio_snapshot_id
    ):
        raise DailyDecisionIntegrityError("stored P8 decision differs from manifest lineage")


def _manifest_snapshot_id(value: DailyDecisionSnapshotManifest) -> str:
    payload = value.model_dump(mode="json", exclude={"snapshot_id"})
    return _content_hash(DAILY_DECISION_MANIFEST_FORMAT_VERSION, payload)


def _daily_manifest_reference(
    manifest: DailyDecisionSnapshotManifest,
    payload: bytes,
) -> ManifestRef:
    local = manifest.decision_time.astimezone(_SHANGHAI)
    return ManifestRef(
        path=PurePosixPath(
            "snapshots",
            f"decision_date={local.date().isoformat()}",
            f"decision_time={local.strftime('%H%M%S%f')}",
            f"snapshot_id={manifest.snapshot_id}",
            "manifest.json",
        ).as_posix(),
        sha256=sha256_bytes(payload),
    )


def _require_manifest_path(
    reference: ManifestRef,
    manifest: DailyDecisionSnapshotManifest,
) -> None:
    expected = _daily_manifest_reference(manifest, canonical_model_bytes(manifest))
    if reference != expected:
        raise DailyDecisionIntegrityError("daily manifest path does not bind its content")


def _publish_report_copies(
    *,
    root: Path,
    manifest: DailyDecisionSnapshotManifest,
    report_json: bytes,
    report_markdown: bytes,
) -> None:
    local_date = manifest.decision_time.astimezone(_SHANGHAI).date()
    directory = (
        root
        / "reports"
        / f"{local_date.year:04d}"
        / f"{local_date.month:02d}"
        / f"{local_date.day:02d}"
    )
    publish_immutable_bytes(
        root=root,
        target=directory / f"{manifest.snapshot_id}.json",
        payload=report_json,
    )
    publish_immutable_bytes(
        root=root,
        target=directory / f"{manifest.snapshot_id}.md",
        payload=report_markdown,
    )


def _require_canonical_json(payload: bytes, *, subject: str) -> None:
    parsed = strict_json_object(payload)
    if canonical_json_bytes(parsed) != payload:
        raise DailyDecisionIntegrityError(f"{subject} is not canonical JSON")


def _load_canonical_model_json[ModelT: BaseModel](
    model_type: type[ModelT],
    payload: bytes,
    *,
    subject: str,
) -> ModelT:
    """Parse JSON with model strictness, then require its one canonical encoding."""

    _require_canonical_json(payload, subject=subject)
    loaded = model_type.model_validate_json(payload, strict=True)
    if canonical_model_bytes(loaded) != payload:
        raise DailyDecisionIntegrityError(f"{subject} is not canonical model JSON")
    return loaded


def _content_hash(domain: str, payload: object) -> str:
    return hashlib.sha256(
        domain.encode("ascii")
        + b"\0"
        + json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()


def _jsonable(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if value is None or type(value) in {str, int, bool}:
        return value
    if hasattr(value, "value") and isinstance(value.value, str):
        return value.value
    raise DailyDecisionIntegrityError(f"unsupported daily-manifest hash value: {type(value)!r}")


__all__ = [
    "DAILY_DECISION_MANIFEST_FORMAT_VERSION",
    "DailyDecisionIntegrityError",
    "DailyDecisionSnapshotManifest",
    "DailyDecisionStorageError",
    "DailyDecisionWriteConflictError",
    "LoadedDailyDecisionSnapshot",
    "PublishedDailyDecisionSnapshot",
    "load_daily_decision_snapshot",
    "publish_daily_decision_snapshot",
]
