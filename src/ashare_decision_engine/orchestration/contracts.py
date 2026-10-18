"""Strict, deterministic contracts for P9 daily operations."""

from __future__ import annotations

import hashlib
import json
import types
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Any, Literal, Self, Union, get_args, get_origin
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ashare_decision_engine.decision.portfolio import (
    PortfolioLedgerSnapshot,
    PriorActionState,
    SecurityPolicyOverlay,
    SecurityRiskClassification,
)
from ashare_decision_engine.orchestration.stages import DailyStage
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

DAILY_RUN_REQUEST_FORMAT_VERSION: Literal["daily-run-request.v1"] = "daily-run-request.v1"
_SHANGHAI = ZoneInfo("Asia/Shanghai")

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
VersionIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"),
]
WarningCode = Annotated[
    str,
    Field(min_length=1, max_length=160, pattern=r"^[A-Z][A-Z0-9_]*$"),
]
Symbol = Annotated[str, Field(pattern=r"^\d{6}\.(?:SH|SZ|BJ)$")]


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        strict=True,
        validate_default=True,
    )


class DailyRunMode(StrEnum):
    HISTORICAL_DRY_RUN = "HISTORICAL_DRY_RUN"
    LIVE_PAPER = "LIVE_PAPER"


class CoreInputState(StrEnum):
    CURRENT = "CURRENT"
    STALE_ACCEPTED = "STALE_ACCEPTED"


class OptionalModelState(StrEnum):
    CURRENT = "CURRENT"
    STALE = "STALE"
    DISABLED = "DISABLED"
    FAILED = "FAILED"


class OperationalHealth(StrEnum):
    GREEN = "GREEN"
    AMBER = "AMBER"
    ORANGE = "ORANGE"
    RED = "RED"


class DailyRunStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class StageStatus(StrEnum):
    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    DISABLED = "DISABLED"
    DEFERRED = "DEFERRED"


class FailureCategory(StrEnum):
    NONE = "NONE"
    INVALID_REQUEST = "INVALID_REQUEST"
    INTEGRITY = "INTEGRITY"
    CRITICAL_INPUT = "CRITICAL_INPUT"
    UPSTREAM_TRANSIENT = "UPSTREAM_TRANSIENT"
    STORAGE = "STORAGE"
    CONFIGURATION = "CONFIGURATION"


class DailyRunRequest(_StrictFrozenModel):
    """Exact P3 and P8 inputs for one offline or paper daily decision."""

    format_version: Literal["daily-run-request.v1"] = DAILY_RUN_REQUEST_FORMAT_VERSION
    mode: DailyRunMode
    decision_time: datetime
    operating_date: date | None = None
    code_version: VersionIdentifier
    decision_snapshot_reference: ManifestRef
    previous_decision_snapshot_reference: ManifestRef | None = None
    portfolio: PortfolioLedgerSnapshot
    classifications: tuple[SecurityRiskClassification, ...] = ()
    policy_overlays: tuple[SecurityPolicyOverlay, ...] = ()
    prior_actions: tuple[PriorActionState, ...] = ()
    focus_symbols: tuple[Symbol, ...] = ()
    core_input_state: CoreInputState = CoreInputState.CURRENT
    optional_model_state: OptionalModelState = OptionalModelState.DISABLED

    @field_validator("portfolio", mode="before")
    @classmethod
    def restore_canonical_json_portfolio(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        """Restore exact JSON scalars before the strict P8 validators run.

        P8 intentionally rejects Python strings in datetime/Decimal fields and
        Python lists in tuple fields. JSON has no native equivalents for those
        types, so the P9 persistence boundary reconstructs them explicitly only
        while Pydantic is validating JSON. The ordinary Python boundary remains
        strict, and the round-trip comparison rejects non-canonical encodings.
        """

        if info.mode != "json" or isinstance(value, PortfolioLedgerSnapshot):
            return value
        restored = _strict_model_from_canonical_json(
            PortfolioLedgerSnapshot,
            value,
        )
        if restored.model_dump(mode="json") != value:
            raise ValueError("portfolio is not canonical JSON")
        return restored

    @field_validator("classifications", mode="before")
    @classmethod
    def restore_canonical_json_classifications(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        return _strict_model_tuple_from_canonical_json(
            value,
            info=info,
            model_type=SecurityRiskClassification,
            field_name="classifications",
        )

    @field_validator("policy_overlays", mode="before")
    @classmethod
    def restore_canonical_json_overlays(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        return _strict_model_tuple_from_canonical_json(
            value,
            info=info,
            model_type=SecurityPolicyOverlay,
            field_name="policy_overlays",
        )

    @field_validator("prior_actions", mode="before")
    @classmethod
    def restore_canonical_json_prior_actions(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        return _strict_model_tuple_from_canonical_json(
            value,
            info=info,
            model_type=PriorActionState,
            field_name="prior_actions",
        )

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("decision_time must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("classifications")
    @classmethod
    def validate_classifications(
        cls,
        value: tuple[SecurityRiskClassification, ...],
    ) -> tuple[SecurityRiskClassification, ...]:
        symbols = tuple(item.symbol for item in value)
        if symbols != tuple(sorted(set(symbols))):
            raise ValueError("classifications must be symbol-sorted and unique")
        return value

    @field_validator("policy_overlays")
    @classmethod
    def validate_overlays(
        cls,
        value: tuple[SecurityPolicyOverlay, ...],
    ) -> tuple[SecurityPolicyOverlay, ...]:
        symbols = tuple(item.symbol for item in value)
        if symbols != tuple(sorted(set(symbols))):
            raise ValueError("policy_overlays must be symbol-sorted and unique")
        return value

    @field_validator("prior_actions")
    @classmethod
    def validate_prior_actions(
        cls,
        value: tuple[PriorActionState, ...],
    ) -> tuple[PriorActionState, ...]:
        symbols = tuple(item.symbol for item in value)
        if symbols != tuple(sorted(set(symbols))):
            raise ValueError("prior_actions must be symbol-sorted and unique")
        return value

    @field_validator("focus_symbols")
    @classmethod
    def validate_focus_symbols(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("focus_symbols must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_request(self) -> Self:
        if self.portfolio.decision_time != self.decision_time:
            raise ValueError("portfolio and daily-run decision clocks differ")
        local_decision_date = self.decision_time.astimezone(_SHANGHAI).date()
        if self.mode is DailyRunMode.LIVE_PAPER:
            if self.operating_date != local_decision_date:
                raise ValueError(
                    "LIVE_PAPER operating_date must equal the Shanghai decision date"
                )
        elif self.operating_date is not None:
            raise ValueError("HISTORICAL_DRY_RUN cannot declare an operating_date")
        if self.previous_decision_snapshot_reference == self.decision_snapshot_reference:
            raise ValueError("previous decision snapshot must differ from the current snapshot")
        return self

    @property
    def request_sha256(self) -> str:
        return canonical_model_sha256(DAILY_RUN_REQUEST_FORMAT_VERSION, self)


def _strict_model_from_canonical_json(
    model_type: type[BaseModel],
    value: object,
) -> BaseModel:
    if type(value) is not dict:
        raise ValueError(f"{model_type.__name__} must be a JSON object")
    restored: dict[str, object] = {}
    for key, item in value.items():
        if type(key) is not str:
            raise ValueError(f"{model_type.__name__} keys must be strings")
        field = model_type.model_fields.get(key)
        restored[key] = (
            item if field is None else _strict_value_from_canonical_json(field.annotation, item)
        )
    return model_type.model_validate(restored, strict=True)


def _strict_model_tuple_from_canonical_json(
    value: object,
    *,
    info: ValidationInfo,
    model_type: type[BaseModel],
    field_name: str,
) -> object:
    if info.mode != "json":
        return value
    if type(value) is not list:
        raise ValueError(f"{field_name} must be a canonical JSON array")
    restored = tuple(_strict_model_from_canonical_json(model_type, item) for item in value)
    if [item.model_dump(mode="json") for item in restored] != value:
        raise ValueError(f"{field_name} is not canonical JSON")
    return restored


def _strict_value_from_canonical_json(annotation: object, value: object) -> object:
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is Annotated:
        return _strict_value_from_canonical_json(arguments[0], value)
    if origin in {Union, types.UnionType}:
        if value is None and type(None) in arguments:
            return None
        candidates = tuple(item for item in arguments if item is not type(None))
        if len(candidates) == 1:
            return _strict_value_from_canonical_json(candidates[0], value)
        return value
    if origin is tuple:
        if type(value) is not list:
            raise ValueError("canonical JSON tuple fields must be arrays")
        if len(arguments) == 2 and arguments[1] is Ellipsis:
            return tuple(_strict_value_from_canonical_json(arguments[0], item) for item in value)
        if len(arguments) != len(value):
            raise ValueError("canonical JSON fixed tuple has the wrong length")
        return tuple(
            _strict_value_from_canonical_json(item_type, item)
            for item_type, item in zip(arguments, value, strict=True)
        )
    if annotation is datetime:
        return _canonical_utc_datetime_from_json(value)
    if annotation is date:
        return _canonical_date_from_json(value)
    if annotation is Decimal:
        return _canonical_decimal_from_json(value)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _strict_model_from_canonical_json(annotation, value)
    if isinstance(annotation, type) and issubclass(annotation, StrEnum):
        if type(value) is not str:
            raise ValueError(f"{annotation.__name__} must be JSON text")
        return annotation(value)
    if annotation is Any:
        return value
    return value


def _canonical_utc_datetime_from_json(value: object) -> datetime:
    if type(value) is not str or not value.endswith("Z"):
        raise ValueError("canonical JSON datetime must be UTC text ending in Z")
    try:
        parsed = datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError as error:
        raise ValueError("canonical JSON datetime is invalid") from error
    canonical = parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if canonical != value:
        raise ValueError("canonical JSON datetime has a non-canonical encoding")
    return parsed


def _canonical_date_from_json(value: object) -> date:
    if type(value) is not str:
        raise ValueError("canonical JSON date must be text")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("canonical JSON date is invalid") from error
    if parsed.isoformat() != value:
        raise ValueError("canonical JSON date has a non-canonical encoding")
    return parsed


def _canonical_decimal_from_json(value: object) -> Decimal:
    if type(value) is not str or not value or len(value) > 256:
        raise ValueError("canonical JSON decimal must be bounded nonempty text")
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("canonical JSON decimal is invalid") from error
    if not parsed.is_finite():
        raise ValueError("canonical JSON decimal must be finite")
    return parsed


class DailyStageSummary(_StrictFrozenModel):
    stage: DailyStage
    status: StageStatus
    attempt_count: Annotated[StrictInt, Field(ge=0, le=1)]
    failure_category: FailureCategory = FailureCategory.NONE
    warnings: tuple[WarningCode, ...] = ()

    @field_validator("warnings")
    @classmethod
    def validate_warnings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("stage warnings must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        requires_failure = self.status in {StageStatus.FAILED, StageStatus.BLOCKED}
        forbids_failure = self.status in {
            StageStatus.SUCCESS,
            StageStatus.DISABLED,
            StageStatus.DEFERRED,
        }
        if requires_failure and self.failure_category is FailureCategory.NONE:
            raise ValueError("failed or blocked stage requires a failure category")
        if forbids_failure and self.failure_category is not FailureCategory.NONE:
            raise ValueError("non-failing stage cannot declare a failure category")
        if self.attempt_count == 0 and self.status not in {
            StageStatus.DISABLED,
            StageStatus.DEFERRED,
            StageStatus.BLOCKED,
        }:
            raise ValueError("an executed stage requires at least one attempt")
        if self.attempt_count != 0 and self.status in {
            StageStatus.DISABLED,
            StageStatus.DEFERRED,
            StageStatus.BLOCKED,
        }:
            raise ValueError("an unexecuted stage cannot declare an attempt")
        return self


class ArtifactFile(_StrictFrozenModel):
    path: Literal["decision.json", "report.json", "report.md", "request.json"]
    sha256: Sha256
    size_bytes: Annotated[StrictInt, Field(gt=0)]


def canonical_model_bytes(value: BaseModel) -> bytes:
    """Serialize one validated model using the P9 canonical JSON profile."""

    if not isinstance(value, BaseModel):
        raise TypeError("value must be a Pydantic BaseModel")
    return json.dumps(
        value.model_dump(mode="json"),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def canonical_model_sha256(domain: str, value: BaseModel) -> str:
    if type(domain) is not str or not domain or domain != domain.strip():
        raise ValueError("hash domain must be canonical nonblank text")
    return hashlib.sha256(domain.encode("ascii") + b"\0" + canonical_model_bytes(value)).hexdigest()


def daily_run_id(request: DailyRunRequest, *, config_sha256: str) -> str:
    """Return the stable logical run ID; wall-clock attempt data is excluded."""

    if type(request) is not DailyRunRequest:
        raise TypeError("request must be a DailyRunRequest")
    if len(config_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in config_sha256
    ):
        raise ValueError("config_sha256 must be a lowercase SHA-256")
    payload = {
        "request_sha256": request.request_sha256,
        "config_sha256": config_sha256,
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("ascii")
    return hashlib.sha256(b"daily-run.v1\0" + encoded).hexdigest()


__all__ = [
    "DAILY_RUN_REQUEST_FORMAT_VERSION",
    "ArtifactFile",
    "CoreInputState",
    "DailyRunMode",
    "DailyRunRequest",
    "DailyRunStatus",
    "DailyStage",
    "DailyStageSummary",
    "FailureCategory",
    "OperationalHealth",
    "OptionalModelState",
    "StageStatus",
    "canonical_model_bytes",
    "canonical_model_sha256",
    "daily_run_id",
]
