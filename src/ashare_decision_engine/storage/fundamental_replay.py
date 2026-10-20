"""Content-addressed Bronze-to-Silver replay evidence for fundamentals.

The attestation stored here is intentionally separate from the generic Silver
manifest.  It binds one exact Bronze provider result, one exact metric
dictionary serialization, one completeness profile, the immutable normalizer
invocation, and one exact Silver manifest.  Loading the attestation reruns the
normalizer offline and requires structural equality with the Silver facts.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Final, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDictionary,
    canonical_fundamental_metric_dictionary_bytes,
)
from ashare_decision_engine.data.fundamentals import FundamentalFactRecord, StatementType
from ashare_decision_engine.data.normalizers.common import NormalizationError, NormalizedBatch
from ashare_decision_engine.data.normalizers.tushare_fundamentals import (
    TUSHARE_FUNDAMENTAL_ORIGINAL_ONLY_V1,
    normalize_tushare_fundamentals,
    require_fundamental_profile_completeness,
)
from ashare_decision_engine.storage.bronze import (
    BronzeStorageError,
    LoadedBronzeResult,
    load_bronze_result,
)
from ashare_decision_engine.storage.fundamental_dictionary import (
    LoadedFundamentalMetricDictionary,
    PublishedFundamentalMetricDictionary,
    load_fundamental_metric_dictionary,
    publish_fundamental_metric_dictionary,
)
from ashare_decision_engine.storage.fundamentals import (
    load_fundamental_fact_history,
    publish_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import (
    LoadedManifest,
    ManifestIntegrityError,
    SilverManifest,
    load_manifest,
    sha256_bytes,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.silver import (
    FUNDAMENTAL_FACT_PIT_SPEC,
    PublishedSilverDataset,
    SilverStorageError,
    SilverWriteContext,
)

FUNDAMENTAL_REPLAY_FORMAT_VERSION: Final[
    Literal["fundamental-bronze-silver-replay.v1"]
] = "fundamental-bronze-silver-replay.v1"

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]*$")]


class FundamentalReplayError(ValueError):
    """Base error for an invalid fundamental replay operation."""


class FundamentalReplayIntegrityError(FundamentalReplayError):
    """Raised when exact bytes cannot reproduce declared Bronze-to-Silver state."""


class FundamentalReplayWriteConflictError(FundamentalReplayIntegrityError):
    """Raised when an immutable replay target already contains unsafe bytes."""


class FundamentalReplayAttestation(BaseModel):
    """Canonical evidence for one deterministic original-statement promotion."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["fundamental-bronze-silver-replay.v1"] = (
        FUNDAMENTAL_REPLAY_FORMAT_VERSION
    )
    dataset: Literal[DatasetName.FUNDAMENTAL_PIT] = DatasetName.FUNDAMENTAL_PIT
    provider: Literal["tushare"] = "tushare"
    normalizer_version: Literal[
        "tushare.financial-statements.original-only-wide-to-long.v1"
    ] = "tushare.financial-statements.original-only-wide-to-long.v1"
    bronze_manifest: ManifestRef
    request_fingerprint: Sha256
    source_schema_version: Annotated[str, Field(min_length=1)]
    source_schema_fingerprint: Sha256
    statement_type: StatementType
    report_type: Literal["1", "6"]
    comp_type: Literal["1", "2", "3", "4"]
    dictionary_version: Identifier
    dictionary_fingerprint: Sha256
    dictionary_manifest: ManifestRef
    dictionary_bytes_sha256: Sha256
    profile_id: Identifier
    raw_row_count: int = Field(gt=0)
    fact_row_count: int = Field(gt=0)
    silver_manifest: ManifestRef
    silver_dataset_version: Sha256
    silver_schema_version: Literal["fundamental_fact_pit.v1"] = (
        "fundamental_fact_pit.v1"
    )
    silver_normalizer_version: Literal["fundamental_fact_pit.normalizer.v1"] = (
        "fundamental_fact_pit.normalizer.v1"
    )
    code_commit: Annotated[str, Field(min_length=1)]
    config_hash: Annotated[str, Field(min_length=1)]
    created_at: datetime

    @field_validator(
        "source_schema_version",
        "code_commit",
        "config_hash",
    )
    @classmethod
    def require_stripped_nonblank(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("text identity fields must not contain surrounding whitespace")
        return value

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_exact_references_and_counts(self) -> Self:
        if self.normalizer_version != TUSHARE_FUNDAMENTAL_ORIGINAL_ONLY_V1:
            raise ValueError(
                "attestation normalizer_version differs from the registered implementation"
            )
        expected_silver_path = PurePosixPath(
            "dataset=fundamental_pit",
            f"version={self.silver_dataset_version}",
            "manifest.json",
        ).as_posix()
        if self.silver_manifest.path != expected_silver_path:
            raise ValueError("silver_manifest path does not bind silver_dataset_version")
        if self.dictionary_manifest.sha256 != self.dictionary_bytes_sha256:
            raise ValueError(
                "dictionary_manifest checksum must equal dictionary_bytes_sha256"
            )
        bronze_parts = PurePosixPath(self.bronze_manifest.path).parts
        if (
            len(bronze_parts) != 5
            or bronze_parts[:3]
            != ("bronze", "provider=tushare", "dataset=fundamental_pit")
            or not bronze_parts[3].startswith("run_id=")
            or not bronze_parts[3].removeprefix("run_id=")
            or bronze_parts[4] != "manifest.json"
        ):
            raise ValueError("bronze_manifest is not a canonical Tushare fundamental run")
        if self.fact_row_count < self.raw_row_count:
            raise ValueError("profile-complete facts require at least one fact per raw row")
        return self


@dataclass(frozen=True, slots=True)
class PublishedFundamentalReplay:
    """Published replay bytes and the exact artifacts they attest."""

    attestation: FundamentalReplayAttestation
    reference: ManifestRef
    path: Path
    bronze: LoadedBronzeResult
    dictionary: PublishedFundamentalMetricDictionary
    normalized: NormalizedBatch[FundamentalFactRecord]
    silver: PublishedSilverDataset
    created: bool


@dataclass(frozen=True, slots=True)
class ReplayedFundamentalPipeline:
    """Fully re-derived, byte-verified Bronze-to-Silver fundamental pipeline."""

    attestation: FundamentalReplayAttestation
    reference: ManifestRef
    path: Path
    bronze: LoadedBronzeResult
    dictionary: LoadedFundamentalMetricDictionary
    normalized: NormalizedBatch[FundamentalFactRecord]
    silver_manifest: LoadedManifest
    facts: tuple[FundamentalFactRecord, ...]


def canonical_fundamental_replay_bytes(
    attestation: FundamentalReplayAttestation,
) -> bytes:
    """Serialize a defensively validated replay attestation as canonical JSON."""

    if not isinstance(attestation, FundamentalReplayAttestation):
        raise TypeError("attestation must be a FundamentalReplayAttestation")
    try:
        canonical = FundamentalReplayAttestation.model_validate(
            attestation.model_dump(mode="python"),
            strict=True,
        )
    except ValidationError as error:  # pragma: no cover - defensive forged-model path
        raise FundamentalReplayIntegrityError(
            f"fundamental replay attestation is invalid: {error}"
        ) from error
    return json.dumps(
        canonical.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")


def fundamental_replay_reference(
    attestation: FundamentalReplayAttestation,
) -> ManifestRef:
    """Return the sole content-addressed location for attestation bytes."""

    digest = sha256_bytes(canonical_fundamental_replay_bytes(attestation))
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            "fundamental-replays",
            f"replay_sha256={digest}",
            "attestation.json",
        ).as_posix(),
        sha256=digest,
    )


def publish_fundamental_replay(
    *,
    layout: LakeLayout,
    bronze_reference: ManifestRef,
    metric_dictionary: FundamentalMetricDictionary,
    profile_id: str,
    code_commit: str,
    config_hash: str,
    created_at: datetime,
) -> PublishedFundamentalReplay:
    """Replay exact Bronze, publish Silver, then persist their exact binding."""

    if not isinstance(layout, LakeLayout):
        raise TypeError("layout must be a LakeLayout")
    if not isinstance(bronze_reference, ManifestRef):
        raise TypeError("bronze_reference must be a ManifestRef")
    normalized_created_at = _aware_utc(created_at, name="created_at")
    _require_nonblank(code_commit, name="code_commit")
    _require_nonblank(config_hash, name="config_hash")
    _require_profile_id(profile_id)
    try:
        layout.ensure()
        bronze = load_bronze_result(layout.root, bronze_reference)
        if bronze.manifest.observed_at > normalized_created_at:
            raise FundamentalReplayIntegrityError(
                "replay created_at precedes the Bronze observation"
            )
        statement_type, report_type, comp_type = _request_profile(bronze)
        normalized = normalize_tushare_fundamentals(
            bronze.result,
            metric_dictionary=metric_dictionary,
        )
        complete_records = require_fundamental_profile_completeness(
            normalized.records,
            metric_dictionary=metric_dictionary,
            profile_id=profile_id,
            source_comp_type=comp_type,
        )
        if complete_records != normalized.records:
            raise FundamentalReplayIntegrityError(
                "profile completeness changed canonical normalized record order"
            )
        published_dictionary = publish_fundamental_metric_dictionary(
            layout.silver,
            metric_dictionary,
        )
        dictionary_bytes = canonical_fundamental_metric_dictionary_bytes(
            published_dictionary.dictionary
        )
        context = SilverWriteContext(
            run_ids=(bronze.manifest.run_id,),
            providers=(bronze.manifest.provider,),
            request_fingerprints=(bronze.manifest.request_fingerprint,),
            source_schema_fingerprints=(bronze.manifest.source_schema_fingerprint,),
            code_commit=code_commit,
            config_hash=config_hash,
            created_at=normalized_created_at,
        )
        silver = publish_fundamental_fact_history(
            layout=layout,
            records=normalized.records,
            context=context,
        )
        _verify_silver_manifest_binding(
            silver.manifest,
            bronze=bronze,
            fact_count=len(normalized.records),
            code_commit=code_commit,
            config_hash=config_hash,
            created_at=normalized_created_at,
        )
        silver_reference = _silver_reference(silver)
        attestation = FundamentalReplayAttestation(
            bronze_manifest=bronze.reference,
            request_fingerprint=bronze.manifest.request_fingerprint,
            source_schema_version=bronze.manifest.source_schema_version,
            source_schema_fingerprint=bronze.manifest.source_schema_fingerprint,
            statement_type=statement_type,
            report_type=cast(Literal["1", "6"], report_type),
            comp_type=cast(Literal["1", "2", "3", "4"], comp_type),
            dictionary_version=metric_dictionary.dictionary_version,
            dictionary_fingerprint=metric_dictionary.fingerprint,
            dictionary_manifest=published_dictionary.reference,
            dictionary_bytes_sha256=sha256_bytes(dictionary_bytes),
            profile_id=profile_id,
            raw_row_count=len(bronze.result.rows),
            fact_row_count=len(normalized.records),
            silver_manifest=silver_reference,
            silver_dataset_version=silver.manifest.dataset_version,
            code_commit=code_commit,
            config_hash=config_hash,
            created_at=normalized_created_at,
        )
        payload = canonical_fundamental_replay_bytes(attestation)
        reference = fundamental_replay_reference(attestation)
        path, created = _publish_attestation_bytes(
            layout.silver,
            reference=reference,
            payload=payload,
        )
        replayed = load_fundamental_replay(
            layout.root,
            reference,
        )
        if replayed.attestation != attestation:
            raise FundamentalReplayIntegrityError(
                "published replay bytes do not restore the declared attestation"
            )
    except FundamentalReplayIntegrityError:
        raise
    except (
        BronzeStorageError,
        ManifestIntegrityError,
        NormalizationError,
        SilverStorageError,
        ValidationError,
        OSError,
        TypeError,
        ValueError,
    ) as error:
        raise FundamentalReplayIntegrityError(
            f"fundamental Bronze-to-Silver publication failed: {error}"
        ) from error

    return PublishedFundamentalReplay(
        attestation=attestation,
        reference=reference,
        path=path,
        bronze=bronze,
        dictionary=published_dictionary,
        normalized=normalized,
        silver=silver,
        created=created,
    )


def load_fundamental_replay(
    data_root: Path,
    reference: ManifestRef,
) -> ReplayedFundamentalPipeline:
    """Hash-first load and deterministically rerun an exact replay attestation."""

    if not isinstance(data_root, Path):
        raise TypeError("data_root must be a Path")
    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    try:
        resolved_data_root = _existing_real_directory(data_root, name="data_root")
        silver_root = _existing_real_directory(
            resolved_data_root / "silver",
            name="Silver root",
        )
        path = _resolve_replay_path(silver_root, reference)
        payload = _read_regular_file(path)
        if sha256_bytes(payload) != reference.sha256:
            raise FundamentalReplayIntegrityError(
                "fundamental replay bytes do not match the exact reference"
            )
        try:
            attestation = FundamentalReplayAttestation.model_validate_json(
                payload,
                strict=True,
            )
        except (ValidationError, ValueError) as error:
            raise FundamentalReplayIntegrityError(
                f"fundamental replay contract validation failed: {error}"
            ) from error
        if payload != canonical_fundamental_replay_bytes(attestation):
            raise FundamentalReplayIntegrityError(
                "fundamental replay bytes are not canonical JSON"
            )
        if fundamental_replay_reference(attestation) != reference:
            raise FundamentalReplayIntegrityError(
                "fundamental replay content does not reproduce its reference"
            )
        loaded_dictionary = load_fundamental_metric_dictionary(
            silver_root,
            attestation.dictionary_manifest,
        )
        dictionary_bytes = canonical_fundamental_metric_dictionary_bytes(
            loaded_dictionary.dictionary
        )
        _verify_dictionary_binding(
            attestation,
            metric_dictionary=loaded_dictionary.dictionary,
            dictionary_bytes=dictionary_bytes,
        )

        bronze = load_bronze_result(resolved_data_root, attestation.bronze_manifest)
        _verify_bronze_binding(attestation, bronze=bronze)
        _, _, source_comp_type = _request_profile(bronze)
        normalized = normalize_tushare_fundamentals(
            bronze.result,
            metric_dictionary=loaded_dictionary.dictionary,
        )
        complete_records = require_fundamental_profile_completeness(
            normalized.records,
            metric_dictionary=loaded_dictionary.dictionary,
            profile_id=attestation.profile_id,
            source_comp_type=source_comp_type,
        )
        if complete_records != normalized.records:
            raise FundamentalReplayIntegrityError(
                "replayed profile completeness changed canonical record order"
            )
        if (
            len(bronze.result.rows) != attestation.raw_row_count
            or len(normalized.records) != attestation.fact_row_count
        ):
            raise FundamentalReplayIntegrityError(
                "replayed raw/fact counts differ from the attestation"
            )

        silver_path = _resolve_silver_manifest_path(
            silver_root,
            attestation.silver_manifest,
        )
        loaded_silver = load_manifest(
            silver_path,
            expected_sha256=attestation.silver_manifest.sha256,
            verify_files=True,
        )
        _verify_silver_manifest_binding(
            loaded_silver.manifest,
            bronze=bronze,
            fact_count=attestation.fact_row_count,
            code_commit=attestation.code_commit,
            config_hash=attestation.config_hash,
            created_at=attestation.created_at,
        )
        facts = load_fundamental_fact_history(
            silver_path,
            expected_manifest_sha256=attestation.silver_manifest.sha256,
        )
        if facts != normalized.records:
            raise FundamentalReplayIntegrityError(
                "Silver facts differ structurally from deterministic Bronze replay"
            )
    except FundamentalReplayIntegrityError:
        raise
    except (
        BronzeStorageError,
        ManifestIntegrityError,
        NormalizationError,
        SilverStorageError,
        OSError,
        TypeError,
        ValueError,
    ) as error:
        raise FundamentalReplayIntegrityError(
            f"fundamental Bronze-to-Silver replay failed: {error}"
        ) from error

    return ReplayedFundamentalPipeline(
        attestation=attestation,
        reference=reference,
        path=path,
        bronze=bronze,
        dictionary=loaded_dictionary,
        normalized=normalized,
        silver_manifest=loaded_silver,
        facts=facts,
    )


def _verify_dictionary_binding(
    attestation: FundamentalReplayAttestation,
    *,
    metric_dictionary: FundamentalMetricDictionary,
    dictionary_bytes: bytes,
) -> None:
    actual = (
        metric_dictionary.dictionary_version,
        metric_dictionary.fingerprint,
        sha256_bytes(dictionary_bytes),
    )
    expected = (
        attestation.dictionary_version,
        attestation.dictionary_fingerprint,
        attestation.dictionary_bytes_sha256,
    )
    if actual != expected:
        raise FundamentalReplayIntegrityError(
            "supplied metric dictionary differs from exact replay evidence"
        )


def _verify_bronze_binding(
    attestation: FundamentalReplayAttestation,
    *,
    bronze: LoadedBronzeResult,
) -> None:
    if bronze.reference != attestation.bronze_manifest:
        raise FundamentalReplayIntegrityError("loaded Bronze reference changed")
    actual = (
        bronze.manifest.provider,
        bronze.manifest.dataset,
        bronze.manifest.request_fingerprint,
        bronze.manifest.source_schema_version,
        bronze.manifest.source_schema_fingerprint,
        len(bronze.result.rows),
    )
    expected = (
        attestation.provider,
        DatasetName.FUNDAMENTAL_PIT,
        attestation.request_fingerprint,
        attestation.source_schema_version,
        attestation.source_schema_fingerprint,
        attestation.raw_row_count,
    )
    if actual != expected:
        raise FundamentalReplayIntegrityError(
            "Bronze lineage differs from the replay attestation"
        )
    if bronze.manifest.observed_at > attestation.created_at:
        raise FundamentalReplayIntegrityError(
            "replay created_at precedes its Bronze observation"
        )
    statement_type, report_type, comp_type = _request_profile(bronze)
    if (
        statement_type is not attestation.statement_type
        or report_type != attestation.report_type
        or comp_type != attestation.comp_type
    ):
        raise FundamentalReplayIntegrityError(
            "Bronze request profile differs from the replay attestation"
        )


def _verify_silver_manifest_binding(
    manifest: SilverManifest,
    *,
    bronze: LoadedBronzeResult,
    fact_count: int,
    code_commit: str,
    config_hash: str,
    created_at: datetime,
) -> None:
    expected = (
        DatasetName.FUNDAMENTAL_PIT,
        FUNDAMENTAL_FACT_PIT_SPEC.table,
        FUNDAMENTAL_FACT_PIT_SPEC.schema_version,
        FUNDAMENTAL_FACT_PIT_SPEC.normalizer_version,
        FUNDAMENTAL_FACT_PIT_SPEC.schema_fingerprint,
        (bronze.manifest.run_id,),
        (bronze.manifest.provider,),
        (bronze.manifest.request_fingerprint,),
        (bronze.manifest.source_schema_fingerprint,),
        fact_count,
        code_commit,
        config_hash,
        created_at.astimezone(UTC),
    )
    actual = (
        manifest.dataset,
        manifest.table,
        manifest.schema_version,
        manifest.normalizer_version,
        manifest.canonical_schema_fingerprint,
        manifest.run_ids,
        manifest.providers,
        manifest.request_fingerprints,
        manifest.source_schema_fingerprints,
        manifest.row_count,
        manifest.code_commit,
        manifest.config_hash,
        manifest.created_at,
    )
    if actual != expected:
        raise FundamentalReplayIntegrityError(
            "Silver manifest does not exactly bind the replay invocation"
        )


def _request_profile(bronze: LoadedBronzeResult) -> tuple[StatementType, str, str]:
    options = bronze.result.request.options
    raw_statement_type = options.get("statement_type")
    report_type = options.get("report_type")
    comp_type = options.get("comp_type")
    if not isinstance(raw_statement_type, str):
        raise FundamentalReplayIntegrityError(
            "Bronze request has no canonical statement_type"
        )
    try:
        statement_type = StatementType(raw_statement_type)
    except ValueError as error:
        raise FundamentalReplayIntegrityError(
            "Bronze request statement_type is unsupported"
        ) from error
    if report_type not in {"1", "6"} or not isinstance(report_type, str):
        raise FundamentalReplayIntegrityError("Bronze request report_type is unsupported")
    if comp_type not in {"1", "2", "3", "4"} or not isinstance(comp_type, str):
        raise FundamentalReplayIntegrityError("Bronze request comp_type is unsupported")
    return statement_type, report_type, comp_type


def _silver_reference(published: PublishedSilverDataset) -> ManifestRef:
    expected_path = PurePosixPath(
        f"dataset={published.manifest.dataset.value}",
        f"version={published.manifest.dataset_version}",
        "manifest.json",
    ).as_posix()
    return ManifestRef(path=expected_path, sha256=published.manifest_sha256)


def _publish_attestation_bytes(
    silver_root: Path,
    *,
    reference: ManifestRef,
    payload: bytes,
) -> tuple[Path, bool]:
    root = _existing_real_directory(silver_root, name="Silver root")
    target = _resolve_replay_path(root, reference, require_exists=False)
    _create_real_parent_directories(root, target.parent)
    if target.exists() or target.is_symlink():
        try:
            existing = _read_regular_file(target)
        except FundamentalReplayIntegrityError as error:
            raise FundamentalReplayWriteConflictError(
                "immutable fundamental replay target is unsafe"
            ) from error
        if existing != payload:
            raise FundamentalReplayWriteConflictError(
                "immutable fundamental replay target contains different bytes"
            )
        return target.resolve(strict=True), False

    descriptor, temporary_name = tempfile.mkstemp(
        dir=target.parent,
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    created = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target, follow_symlinks=False)
            created = True
        except FileExistsError:
            existing = _read_regular_file(target)
            if existing != payload:
                raise FundamentalReplayWriteConflictError(
                    "immutable fundamental replay target contains different bytes"
                ) from None
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_directory(target.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return target.resolve(strict=True), created


def _resolve_replay_path(
    silver_root: Path,
    reference: ManifestRef,
    *,
    require_exists: bool = True,
) -> Path:
    expected = PurePosixPath(
        "_metadata",
        "fundamental-replays",
        f"replay_sha256={reference.sha256}",
        "attestation.json",
    ).as_posix()
    if reference.path != expected:
        raise FundamentalReplayIntegrityError(
            "fundamental replay reference is not its canonical content-addressed path"
        )
    candidate = silver_root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(silver_root):  # pragma: no cover - ManifestRef invariant
        raise FundamentalReplayIntegrityError("fundamental replay path escapes Silver root")
    _reject_symlink_components(silver_root, candidate)
    if require_exists and not candidate.exists():
        raise FundamentalReplayIntegrityError("fundamental replay artifact is missing")
    return candidate


def _resolve_silver_manifest_path(
    silver_root: Path,
    reference: ManifestRef,
) -> Path:
    candidate = silver_root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(silver_root):  # pragma: no cover - ManifestRef invariant
        raise FundamentalReplayIntegrityError("Silver manifest path escapes Silver root")
    _reject_symlink_components(silver_root, candidate)
    if not candidate.exists():
        raise FundamentalReplayIntegrityError("Silver manifest is missing")
    return candidate


def _existing_real_directory(path: Path, *, name: str) -> Path:
    supplied = path.absolute()
    if supplied.is_symlink():
        raise FundamentalReplayIntegrityError(f"{name} must not be a symbolic link")
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise FundamentalReplayIntegrityError(f"{name} does not exist") from error
    if not resolved.is_dir():
        raise FundamentalReplayIntegrityError(f"{name} must be a directory")
    return resolved


def _reject_symlink_components(root: Path, candidate: Path) -> None:
    current = root
    for component in candidate.relative_to(root).parts:
        current /= component
        if current.is_symlink():
            raise FundamentalReplayIntegrityError(
                "fundamental replay path contains a symbolic link"
            )


def _create_real_parent_directories(root: Path, parent: Path) -> None:
    current = root
    for component in parent.relative_to(root).parts:
        candidate = current / component
        created = False
        try:
            candidate.mkdir()
            created = True
        except FileExistsError:
            pass
        try:
            mode = candidate.lstat().st_mode
        except OSError as error:
            raise FundamentalReplayIntegrityError(
                "fundamental replay parent cannot be inspected"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise FundamentalReplayIntegrityError(
                "fundamental replay parent is not a real directory"
            )
        if created:
            _fsync_directory(current)
        current = candidate


def _read_regular_file(path: Path) -> bytes:
    try:
        mode = path.lstat().st_mode
    except OSError as error:
        raise FundamentalReplayIntegrityError(
            "fundamental replay artifact cannot be inspected"
        ) from error
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise FundamentalReplayIntegrityError(
            "fundamental replay artifact is not a regular file"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise FundamentalReplayIntegrityError(
            "fundamental replay artifact cannot be opened safely"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise FundamentalReplayIntegrityError(
                "fundamental replay artifact is not a regular file"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            return handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _aware_utc(value: datetime, *, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise FundamentalReplayError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _require_nonblank(value: str, *, name: str) -> None:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise FundamentalReplayError(f"{name} must be a stripped nonblank string")


def _require_profile_id(value: str) -> None:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[a-z][a-z0-9_.-]*", value) is None
    ):
        raise FundamentalReplayError("profile_id must be a canonical identifier")


__all__ = [
    "FUNDAMENTAL_REPLAY_FORMAT_VERSION",
    "FundamentalReplayAttestation",
    "FundamentalReplayError",
    "FundamentalReplayIntegrityError",
    "FundamentalReplayWriteConflictError",
    "PublishedFundamentalReplay",
    "ReplayedFundamentalPipeline",
    "canonical_fundamental_replay_bytes",
    "fundamental_replay_reference",
    "load_fundamental_replay",
    "publish_fundamental_replay",
]
