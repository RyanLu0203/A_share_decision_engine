"""Immutable, replay-verified expected-universe snapshot artifacts.

The serialized snapshot is evidence, not authority.  Both publication and
loading replay the exact security-master and trading-calendar manifests named
by the artifact.  Only that replay result is allowed to cross the public load
boundary as a manifest-attested :class:`ExpectedUniverseSnapshot`.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Final, Literal, Never, Self, cast
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.expected_universe import ExpectedUniverseSnapshot
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage.manifest import ManifestIntegrityError, sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot

EXPECTED_UNIVERSE_ARTIFACT_FORMAT_VERSION: Final[Literal["expected-universe-artifact.v1"]] = (
    "expected-universe-artifact.v1"
)
_SHANGHAI = ZoneInfo("Asia/Shanghai")

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type ExchangeValue = Literal["BSE", "SSE", "SZSE"]


class ExpectedUniverseArtifactIntegrityError(ManifestIntegrityError):
    """Raised when an expected-universe artifact cannot be trusted exactly."""


class ExpectedUniverseArtifactWriteConflictError(ExpectedUniverseArtifactIntegrityError):
    """Raised when an immutable snapshot target contains different bytes."""


class _StrictFrozenPayload(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class _ProviderSymbolPayload(_StrictFrozenPayload):
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    symbol: Annotated[str, Field(min_length=1)]


class _PITMetadataPayload(_StrictFrozenPayload):
    event_time: str
    available_at: str | None
    observed_at: str
    ingested_at: str
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    source_record_id: str | None
    source_updated_at: str | None
    revision_id: str | None
    ingestion_run_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=128,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
        ),
    ]

    @field_validator(
        "event_time",
        "available_at",
        "observed_at",
        "ingested_at",
        "source_updated_at",
    )
    @classmethod
    def require_canonical_utc_timestamp(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _parse_canonical_utc_datetime(value)
        return value


class _SecurityMasterRecordPayload(_StrictFrozenPayload):
    schema_version: Literal["security_master.v1"]
    symbol: Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]
    provider_symbols: Annotated[tuple[_ProviderSymbolPayload, ...], Field(min_length=1)]
    exchange: ExchangeValue
    board: Literal["MAIN", "SME", "STAR", "CHINEXT", "BSE"]
    security_type: Literal["A_SHARE"]
    currency: Literal["CNY"]
    list_date: str
    delist_date: str | None
    effective_name: Annotated[str, Field(min_length=1)]
    listing_status: Literal["PRELISTED", "LISTED", "DELISTED"]
    risk_warning_status: Literal["NORMAL", "ST", "STAR_ST", "OTHER_RISK_WARNING"]
    lot_size: Annotated[StrictInt, Field(gt=0)]
    effective_from: str
    effective_to: str | None
    pit: _PITMetadataPayload

    @field_validator("list_date", "delist_date", "effective_from", "effective_to")
    @classmethod
    def require_canonical_date(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _parse_canonical_date(value)
        return value


class _CoveragePolicyPayload(_StrictFrozenPayload):
    format_version: Literal["expected-universe-coverage-policy.v1"]
    supported_exchanges: tuple[ExchangeValue, ...]
    unsupported_exchanges: tuple[ExchangeValue, ...]
    policy_hash: Sha256


class ExpectedUniverseSnapshotPayload(_StrictFrozenPayload):
    """Strict JSON-native representation of every durable snapshot field.

    Dates and datetimes remain canonical strings at this wire boundary.  This
    avoids granting the deserialized domain model its deliberately ephemeral
    manifest attestation while still rejecting JSON type coercion.
    """

    format_version: Literal["expected-universe-snapshot.v1"]
    decision_time: str
    trade_date: str
    requested_exchanges: Annotated[tuple[ExchangeValue, ...], Field(min_length=1)]
    covered_exchanges: tuple[ExchangeValue, ...]
    unsupported_exchanges: tuple[ExchangeValue, ...]
    open_exchanges: tuple[ExchangeValue, ...]
    coverage_status: Literal["FULL_A_SHARE", "SCOPED", "DEGRADED"]
    full_a_share: StrictBool
    coverage_policy: _CoveragePolicyPayload
    security_master_version: Sha256
    calendar_version: Sha256
    records: tuple[_SecurityMasterRecordPayload, ...]
    symbols: tuple[str, ...]
    universe_count: Annotated[StrictInt, Field(ge=0)]
    warning_codes: tuple[str, ...]
    universe_hash: Sha256

    @field_validator("decision_time")
    @classmethod
    def require_canonical_decision_time(cls, value: str) -> str:
        _parse_canonical_utc_datetime(value)
        return value

    @field_validator("trade_date")
    @classmethod
    def require_canonical_trade_date(cls, value: str) -> str:
        _parse_canonical_date(value)
        return value

    @field_validator(
        "requested_exchanges",
        "covered_exchanges",
        "unsupported_exchanges",
        "open_exchanges",
    )
    @classmethod
    def require_ordered_unique_exchanges(
        cls,
        value: tuple[ExchangeValue, ...],
    ) -> tuple[ExchangeValue, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("snapshot exchanges must be sorted and unique")
        return value

    @field_validator("symbols", "warning_codes")
    @classmethod
    def require_ordered_unique_strings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item for item in value) or value != tuple(sorted(set(value))):
            raise ValueError("snapshot strings must be nonblank, sorted, and unique")
        return value

    @model_validator(mode="after")
    def validate_redundant_fields(self) -> Self:
        decision_time = _parse_canonical_utc_datetime(self.decision_time)
        trade_date = _parse_canonical_date(self.trade_date)
        if decision_time.astimezone(_SHANGHAI).date() != trade_date:
            raise ValueError("trade_date must equal the Shanghai decision date")
        record_symbols = tuple(record.symbol for record in self.records)
        if record_symbols != tuple(sorted(set(record_symbols))):
            raise ValueError("snapshot records must be sorted and symbol-unique")
        if self.symbols != record_symbols:
            raise ValueError("symbols must exactly match snapshot records")
        if self.universe_count != len(self.records):
            raise ValueError("universe_count must equal snapshot record count")
        return self

    @classmethod
    def from_snapshot(cls, snapshot: ExpectedUniverseSnapshot) -> Self:
        """Copy all public fields without copying the ephemeral attestation."""

        if not isinstance(snapshot, ExpectedUniverseSnapshot):
            raise TypeError("snapshot must be an ExpectedUniverseSnapshot")
        payload = json.dumps(
            snapshot.model_dump(mode="json", exclude_none=False),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return cls.model_validate_json(payload, strict=True)


class ExpectedUniverseArtifact(BaseModel):
    """Strict wire contract retaining a snapshot and both replay roots.

    The nested ``snapshot`` has no durable manifest attestation after JSON
    serialization.  Callers must therefore use :func:`load_expected_universe_artifact`,
    which ignores that missing capability and returns a newly replayed snapshot.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["expected-universe-artifact.v1"]
    security_master_manifest: ManifestRef
    calendar_manifest: ManifestRef
    snapshot: ExpectedUniverseSnapshotPayload

    @model_validator(mode="after")
    def validate_source_path_bindings(self) -> Self:
        expected_security_path = _source_manifest_path(
            dataset="security_master",
            dataset_version=self.snapshot.security_master_version,
        )
        if self.security_master_manifest.path != expected_security_path:
            raise ValueError("security-master manifest path does not match the snapshot version")
        expected_calendar_path = _source_manifest_path(
            dataset="trading_calendar",
            dataset_version=self.snapshot.calendar_version,
        )
        if self.calendar_manifest.path != expected_calendar_path:
            raise ValueError("calendar manifest path does not match the snapshot version")
        return self

    @classmethod
    def from_snapshot(
        cls,
        snapshot: ExpectedUniverseSnapshot,
        *,
        security_master_manifest: ManifestRef,
        calendar_manifest: ManifestRef,
    ) -> Self:
        """Build the strict wire object from one validated domain snapshot."""

        return cls(
            format_version=EXPECTED_UNIVERSE_ARTIFACT_FORMAT_VERSION,
            security_master_manifest=security_master_manifest,
            calendar_manifest=calendar_manifest,
            snapshot=ExpectedUniverseSnapshotPayload.from_snapshot(snapshot),
        )


@dataclass(frozen=True, slots=True)
class PublishedExpectedUniverseArtifact:
    """One immutable publication and the exact ref used by batch scope."""

    artifact: ExpectedUniverseArtifact
    ref: ManifestRef
    path: Path
    created: bool


class _DuplicateJsonKeyError(ValueError):
    pass


def canonical_expected_universe_artifact_bytes(
    artifact: ExpectedUniverseArtifact,
) -> bytes:
    """Serialize an artifact to its sole accepted UTF-8 representation."""

    if not isinstance(artifact, ExpectedUniverseArtifact):
        raise TypeError("artifact must be an ExpectedUniverseArtifact")
    return json.dumps(
        artifact.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def expected_universe_artifact_reference(
    artifact: ExpectedUniverseArtifact,
) -> ManifestRef:
    """Return the canonical content-addressed ref for an artifact's exact bytes."""

    digest = sha256_bytes(canonical_expected_universe_artifact_bytes(artifact))
    return ManifestRef(
        path=PurePosixPath(
            "_metadata",
            "expected-universe",
            "snapshots",
            f"snapshot_sha256={digest}",
            "snapshot.json",
        ).as_posix(),
        sha256=digest,
    )


def write_expected_universe_artifact(
    root: Path,
    snapshot: ExpectedUniverseSnapshot,
    *,
    security_master_manifest: ManifestRef,
    calendar_manifest: ManifestRef,
) -> PublishedExpectedUniverseArtifact:
    """Replay, compare, and atomically publish one immutable snapshot artifact.

    ``root`` is the existing Silver root containing both referenced manifests.
    Publication is idempotent only for exact canonical bytes and never replaces
    an existing target.
    """

    if not isinstance(snapshot, ExpectedUniverseSnapshot):
        raise TypeError("snapshot must be an ExpectedUniverseSnapshot")
    if not isinstance(security_master_manifest, ManifestRef):
        raise TypeError("security_master_manifest must be a ManifestRef")
    if not isinstance(calendar_manifest, ManifestRef):
        raise TypeError("calendar_manifest must be a ManifestRef")
    try:
        snapshot.require_manifest_attestation()
    except ValueError as error:
        raise ExpectedUniverseArtifactIntegrityError(
            "snapshot must be manifest-attested before publication"
        ) from error

    try:
        artifact = ExpectedUniverseArtifact.from_snapshot(
            snapshot,
            security_master_manifest=security_master_manifest,
            calendar_manifest=calendar_manifest,
        )
    except ValidationError as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe artifact contract validation failed: {error}"
        ) from error

    resolved_root = _resolve_existing_root(root)
    replayed = _replay_snapshot(resolved_root, artifact)
    _require_exact_snapshot_match(
        ExpectedUniverseSnapshotPayload.from_snapshot(snapshot),
        replayed,
    )

    payload = canonical_expected_universe_artifact_bytes(artifact)
    reference = expected_universe_artifact_reference(artifact)
    target = _resolve_artifact_candidate(resolved_root, reference)
    _create_safe_parent_directories(resolved_root, target.parent)

    if target.is_symlink() or target.exists():
        _require_existing_target_matches(target, payload)
        return PublishedExpectedUniverseArtifact(
            artifact=artifact,
            ref=reference,
            path=target,
            created=False,
        )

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
            _require_existing_target_matches(target, payload)
        finally:
            temporary.unlink(missing_ok=True)
        _fsync_directory(target.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        if created:
            _fsync_directory_best_effort(target.parent)
        raise

    return PublishedExpectedUniverseArtifact(
        artifact=artifact,
        ref=reference,
        path=target,
        created=created,
    )


def load_expected_universe_artifact(
    root: Path,
    reference: ManifestRef,
) -> ExpectedUniverseSnapshot:
    """Hash-first load and return a newly replayed, manifest-attested snapshot."""

    if not isinstance(reference, ManifestRef):
        raise TypeError("reference must be a ManifestRef")
    resolved_root = _resolve_existing_root(root)
    target = _resolve_artifact_candidate(resolved_root, reference)
    _, payload = _read_regular_file_without_symlinks(target)

    # Exact-byte integrity deliberately precedes all JSON interpretation.
    exact_digest = sha256_bytes(payload)
    if exact_digest != reference.sha256:
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact byte checksum does not match its exact reference"
        )

    raw_object = _strict_json_object(payload)
    if raw_object.get("format_version") != EXPECTED_UNIVERSE_ARTIFACT_FORMAT_VERSION:
        raise ExpectedUniverseArtifactIntegrityError(
            "unknown expected-universe artifact format_version"
        )
    try:
        artifact = ExpectedUniverseArtifact.model_validate_json(payload, strict=True)
    except (ValidationError, ValueError) as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe artifact contract validation failed: {error}"
        ) from error
    if payload != canonical_expected_universe_artifact_bytes(artifact):
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact bytes are not in canonical JSON form"
        )
    if expected_universe_artifact_reference(artifact) != reference:
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact content does not reproduce its exact reference"
        )

    replayed = _replay_snapshot(resolved_root, artifact)
    _require_exact_snapshot_match(artifact.snapshot, replayed)
    replayed.require_manifest_attestation()
    return replayed


def _replay_snapshot(
    root: Path,
    artifact: ExpectedUniverseArtifact,
) -> ExpectedUniverseSnapshot:
    security_path = _resolve_source_manifest(
        root,
        artifact.security_master_manifest,
        dataset="security_master",
        dataset_version=artifact.snapshot.security_master_version,
    )
    calendar_path = _resolve_source_manifest(
        root,
        artifact.calendar_manifest,
        dataset="trading_calendar",
        dataset_version=artifact.snapshot.calendar_version,
    )
    try:
        return load_expected_universe_snapshot(
            security_master_manifest_path=security_path,
            security_master_manifest_sha256=artifact.security_master_manifest.sha256,
            calendar_manifest_path=calendar_path,
            calendar_manifest_sha256=artifact.calendar_manifest.sha256,
            decision_time=_parse_canonical_utc_datetime(artifact.snapshot.decision_time),
            trade_date=_parse_canonical_date(artifact.snapshot.trade_date),
            exchanges=tuple(
                Exchange(exchange) for exchange in artifact.snapshot.requested_exchanges
            ),
        )
    except (ManifestIntegrityError, TypeError, ValueError) as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe source replay failed: {error}"
        ) from error


def _require_exact_snapshot_match(
    declared: ExpectedUniverseSnapshotPayload,
    replayed: ExpectedUniverseSnapshot,
) -> None:
    replayed_payload = ExpectedUniverseSnapshotPayload.from_snapshot(replayed)
    if declared != replayed_payload or declared.universe_hash != replayed.universe_hash:
        raise ExpectedUniverseArtifactIntegrityError(
            "declared expected-universe snapshot does not exactly match manifest replay"
        )


def _parse_canonical_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError("date must use canonical YYYY-MM-DD form") from error
    if parsed.isoformat() != value:
        raise ValueError("date must use canonical YYYY-MM-DD form")
    return parsed


def _parse_canonical_utc_datetime(value: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("datetime must be canonical UTC with a Z suffix")
    try:
        parsed = datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError as error:
        raise ValueError("datetime must be canonical UTC ISO-8601") from error
    normalized = parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if parsed.tzinfo is None or parsed.utcoffset() is None or normalized != value:
        raise ValueError("datetime must be canonical UTC ISO-8601")
    return parsed.astimezone(UTC)


def _source_manifest_path(*, dataset: str, dataset_version: str) -> str:
    return PurePosixPath(
        f"dataset={dataset}",
        f"version={dataset_version}",
        "manifest.json",
    ).as_posix()


def _resolve_source_manifest(
    root: Path,
    reference: ManifestRef,
    *,
    dataset: str,
    dataset_version: str,
) -> Path:
    _require_sha256(reference.sha256, name=f"{dataset} manifest SHA-256")
    _validate_safe_relative_path(reference.path)
    expected_path = _source_manifest_path(
        dataset=dataset,
        dataset_version=dataset_version,
    )
    if reference.path != expected_path:
        raise ExpectedUniverseArtifactIntegrityError(
            f"{dataset} manifest path does not match the snapshot version"
        )
    candidate = root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(root):
        raise ExpectedUniverseArtifactIntegrityError(
            f"{dataset} manifest reference escapes the Silver root"
        )
    _require_existing_path_without_symlinks(candidate)
    return candidate


def _resolve_existing_root(root: Path) -> Path:
    if not isinstance(root, Path):
        raise TypeError("root must be a Path")
    supplied = root.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        resolved = supplied.resolve(strict=True)
    except OSError as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"Silver root is missing: {supplied}"
        ) from error
    if not resolved.is_dir():
        raise ExpectedUniverseArtifactIntegrityError(f"Silver root is not a directory: {supplied}")
    return resolved


def _resolve_artifact_candidate(root: Path, reference: ManifestRef) -> Path:
    _require_artifact_reference(reference)
    candidate = root.joinpath(*PurePosixPath(reference.path).parts)
    if not candidate.is_relative_to(root):
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact reference escapes its root"
        )
    _reject_existing_symlink_components(candidate)
    return candidate


def _require_artifact_reference(reference: ManifestRef) -> None:
    _require_sha256(reference.sha256, name="expected-universe artifact SHA-256")
    _validate_safe_relative_path(reference.path)
    expected = PurePosixPath(
        "_metadata",
        "expected-universe",
        "snapshots",
        f"snapshot_sha256={reference.sha256}",
        "snapshot.json",
    ).as_posix()
    if reference.path != expected:
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact reference must exactly match "
            "_metadata/expected-universe/snapshots/"
            "snapshot_sha256=<sha256>/snapshot.json"
        )


def _create_safe_parent_directories(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact parent escapes its root"
        )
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
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe directory cannot be inspected safely: {candidate}"
            ) from error
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe path component is not a real directory: {candidate}"
            )
        if created:
            _fsync_directory(current)
        current = candidate
    _require_existing_path_without_symlinks(parent)


def _read_regular_file_without_symlinks(path: Path) -> tuple[Path, bytes]:
    supplied = path.absolute()
    _require_existing_path_without_symlinks(supplied)
    try:
        mode = supplied.lstat().st_mode
    except OSError as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe artifact cannot be inspected safely: {supplied}"
        ) from error
    if not stat.S_ISREG(mode):
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe artifact is not a regular file: {supplied}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(supplied, flags)
    except OSError as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe artifact cannot be opened safely: {supplied}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe artifact is not a regular file: {supplied}"
            )
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read()
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return supplied.resolve(strict=True), payload


def _require_existing_target_matches(target: Path, payload: bytes) -> None:
    try:
        _, existing = _read_regular_file_without_symlinks(target)
    except ExpectedUniverseArtifactIntegrityError as error:
        raise ExpectedUniverseArtifactWriteConflictError(
            "immutable expected-universe target is unsafe or not a regular file"
        ) from error
    if existing != payload:
        raise ExpectedUniverseArtifactWriteConflictError(
            "immutable expected-universe target already contains different bytes"
        )


def _strict_json_object(payload: bytes) -> dict[str, object]:
    try:
        text = payload.decode("utf-8")
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
            parse_float=_reject_json_float,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        _DuplicateJsonKeyError,
    ) as error:
        raise ExpectedUniverseArtifactIntegrityError(
            f"expected-universe artifact is not strict JSON: {error}"
        ) from error
    if not isinstance(value, dict):
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe artifact JSON root must be an object"
        )
    return cast(dict[str, object], value)


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Never:
    raise _DuplicateJsonKeyError(f"non-finite JSON constant is forbidden: {value}")


def _reject_json_float(value: str) -> Never:
    raise _DuplicateJsonKeyError(
        f"floating-point JSON numbers are forbidden in this contract: {value}"
    )


def _require_existing_path_without_symlinks(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as error:
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe path does not exist: {current}"
            ) from error
        except OSError as error:
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe path contains a symbolic link: {current}"
            )


def _reject_existing_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        except OSError as error:
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe path cannot be inspected: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise ExpectedUniverseArtifactIntegrityError(
                f"expected-universe artifact path contains a symbolic link: {current}"
            )


def _validate_safe_relative_path(value: str) -> None:
    if not isinstance(value, str) or "\\" in value or "\x00" in value:
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe reference must use safe POSIX relative syntax"
        )
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    parts = value.split("/")
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or any(part in {"", ".", ".."} for part in parts)
        or posix.as_posix() != value
    ):
        raise ExpectedUniverseArtifactIntegrityError(
            "expected-universe reference must be normalized and root-relative"
        )


def _require_sha256(value: str, *, name: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ExpectedUniverseArtifactIntegrityError(f"{name} must be a lower-case SHA-256")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory_best_effort(path: Path) -> None:
    with suppress(OSError):
        _fsync_directory(path)


__all__ = [
    "EXPECTED_UNIVERSE_ARTIFACT_FORMAT_VERSION",
    "ExpectedUniverseArtifact",
    "ExpectedUniverseArtifactIntegrityError",
    "ExpectedUniverseArtifactWriteConflictError",
    "PublishedExpectedUniverseArtifact",
    "canonical_expected_universe_artifact_bytes",
    "expected_universe_artifact_reference",
    "load_expected_universe_artifact",
    "write_expected_universe_artifact",
]
