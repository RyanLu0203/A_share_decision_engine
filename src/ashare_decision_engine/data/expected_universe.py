"""Manifest-attested point-in-time expected-universe snapshots."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.security_master import (
    Exchange,
    ListingStatus,
    SecurityMasterRecord,
)

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_ALL_A_SHARE_EXCHANGES = tuple(sorted(Exchange, key=lambda item: item.value))


class UniverseCoverageStatus(StrEnum):
    """Whether one snapshot proves full A-share or only narrower coverage."""

    FULL_A_SHARE = "FULL_A_SHARE"
    SCOPED = "SCOPED"
    DEGRADED = "DEGRADED"


class ExpectedUniverseCoveragePolicy(BaseModel):
    """Versioned code policy separating supported from explicitly unsupported calendars."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["expected-universe-coverage-policy.v1"]
    supported_exchanges: tuple[Exchange, ...]
    unsupported_exchanges: tuple[Exchange, ...]
    policy_hash: Sha256

    @field_validator("supported_exchanges", "unsupported_exchanges")
    @classmethod
    def validate_exchange_sequence(
        cls,
        value: tuple[Exchange, ...],
    ) -> tuple[Exchange, ...]:
        _require_canonical_exchanges(value, field_name="coverage policy exchanges")
        return value

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        supported = set(self.supported_exchanges)
        unsupported = set(self.unsupported_exchanges)
        if supported & unsupported:
            raise ValueError("supported and unsupported exchanges must be disjoint")
        if supported | unsupported != set(_ALL_A_SHARE_EXCHANGES):
            raise ValueError("coverage policy must classify every A-share exchange")
        expected_hash = _coverage_policy_hash(
            format_version=self.format_version,
            supported_exchanges=self.supported_exchanges,
            unsupported_exchanges=self.unsupported_exchanges,
        )
        if self.policy_hash != expected_hash:
            raise ValueError("coverage policy hash does not match its canonical contents")
        return self


@dataclass(frozen=True, slots=True)
class _SnapshotAttestation:
    """Ephemeral proof that trusted replay loaders constructed this object."""

    snapshot_sha256: str
    security_master_manifest_sha256: str
    calendar_manifest_sha256: str


class ExpectedUniverseSnapshot(BaseModel):
    """Immutable expected symbols derived from manifest-pinned PIT-safe sources.

    Serialization deliberately omits the ephemeral attestation. A deserialized
    contract must be rebuilt from its pinned manifests before a completeness gate
    will trust it; a caller cannot promote a self-declared record subset merely by
    filling in version and hash strings.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    format_version: Literal["expected-universe-snapshot.v1"] = "expected-universe-snapshot.v1"
    decision_time: datetime
    trade_date: date
    requested_exchanges: Annotated[tuple[Exchange, ...], Field(min_length=1)]
    covered_exchanges: tuple[Exchange, ...]
    unsupported_exchanges: tuple[Exchange, ...]
    open_exchanges: tuple[Exchange, ...]
    coverage_status: UniverseCoverageStatus
    full_a_share: StrictBool
    coverage_policy: ExpectedUniverseCoveragePolicy
    security_master_version: Sha256
    calendar_version: Sha256
    records: tuple[SecurityMasterRecord, ...]
    symbols: tuple[str, ...]
    universe_count: Annotated[StrictInt, Field(ge=0)]
    warning_codes: tuple[str, ...]
    universe_hash: Sha256

    _manifest_attestation: _SnapshotAttestation | None = PrivateAttr(default=None)

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("decision_time must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("trade_date", mode="before")
    @classmethod
    def require_exact_date(cls, value: object) -> object:
        if type(value) is not date:
            raise ValueError("trade_date must be an exact date")
        return value

    @field_validator(
        "requested_exchanges",
        "covered_exchanges",
        "unsupported_exchanges",
        "open_exchanges",
    )
    @classmethod
    def validate_exchanges(cls, value: tuple[Exchange, ...]) -> tuple[Exchange, ...]:
        _require_canonical_exchanges(value, field_name="snapshot exchanges")
        return value

    @field_validator("records")
    @classmethod
    def validate_record_order(
        cls,
        value: tuple[SecurityMasterRecord, ...],
    ) -> tuple[SecurityMasterRecord, ...]:
        symbols = tuple(record.symbol for record in value)
        if symbols != tuple(sorted(set(symbols))):
            raise ValueError("expected-universe records must be sorted and symbol-unique")
        return value

    @field_validator("symbols")
    @classmethod
    def validate_symbol_order(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not symbol for symbol in value):
            raise ValueError("expected-universe symbols must not be blank")
        if value != tuple(sorted(set(value))):
            raise ValueError("expected-universe symbols must be sorted and unique")
        return value

    @field_validator("warning_codes")
    @classmethod
    def validate_warning_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not code for code in value):
            raise ValueError("warning codes must not be blank")
        if value != tuple(sorted(set(value))):
            raise ValueError("warning codes must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.trade_date != self.decision_time.astimezone(_SHANGHAI).date():
            raise ValueError("trade_date must equal the Shanghai decision date")

        requested = set(self.requested_exchanges)
        covered = set(self.covered_exchanges)
        unsupported = set(self.unsupported_exchanges)
        if covered & unsupported or covered | unsupported != requested:
            raise ValueError("covered and unsupported exchanges must partition requested scope")
        expected_covered = requested & set(self.coverage_policy.supported_exchanges)
        expected_unsupported = requested & set(self.coverage_policy.unsupported_exchanges)
        if covered != expected_covered or unsupported != expected_unsupported:
            raise ValueError("snapshot coverage does not match its versioned policy")
        if not set(self.open_exchanges) <= covered:
            raise ValueError("open exchanges must be a subset of covered exchanges")

        expected_status = _coverage_status(
            requested_exchanges=self.requested_exchanges,
            unsupported_exchanges=self.unsupported_exchanges,
        )
        if self.coverage_status is not expected_status:
            raise ValueError("coverage_status does not match the proven exchange scope")
        if self.full_a_share is not (expected_status is UniverseCoverageStatus.FULL_A_SHARE):
            raise ValueError("full_a_share does not match coverage_status")

        expected_warnings = _coverage_warning_codes(
            coverage_status=expected_status,
            unsupported_exchanges=self.unsupported_exchanges,
        )
        if self.warning_codes != expected_warnings:
            raise ValueError("warning_codes do not match coverage status")

        record_symbols = tuple(record.symbol for record in self.records)
        if self.symbols != record_symbols:
            raise ValueError("symbols must exactly match the ordered record symbols")
        if self.universe_count != len(self.records):
            raise ValueError("universe_count must equal the number of records")
        for record in self.records:
            if record.exchange not in set(self.open_exchanges):
                raise ValueError("expected record belongs to an exchange not open in this snapshot")
            if (
                record.listing_status is not ListingStatus.LISTED
                or not record.is_effective_on(self.trade_date)
                or not record.is_legally_listed_on(self.trade_date)
            ):
                raise ValueError("expected record is not legally listed and effective")
            if not record.pit.is_available_by(self.decision_time):
                raise ValueError("expected record was unavailable at decision_time")

        if self.universe_hash != _expected_universe_hash(self):
            raise ValueError("universe_hash does not match canonical snapshot contents")
        return self

    def require_manifest_attestation(self) -> None:
        """Fail closed unless verified replay loaders built this exact object."""

        if self.universe_hash != _expected_universe_hash(self):
            raise ValueError("expected-universe snapshot was modified after validation")
        attestation = self._manifest_attestation
        if attestation is None:
            raise ValueError("expected-universe snapshot is not manifest-attested")
        if attestation.snapshot_sha256 != _snapshot_sha256(self):
            raise ValueError("expected-universe snapshot no longer matches its attestation")


def _create_manifest_attested_snapshot(
    *,
    decision_time: datetime,
    trade_date: date,
    requested_exchanges: tuple[Exchange, ...],
    covered_exchanges: tuple[Exchange, ...],
    unsupported_exchanges: tuple[Exchange, ...],
    open_exchanges: tuple[Exchange, ...],
    security_master_version: str,
    calendar_version: str,
    records: tuple[SecurityMasterRecord, ...],
    security_master_manifest_sha256: str,
    calendar_manifest_sha256: str,
) -> ExpectedUniverseSnapshot:
    """Internal construction boundary used only after exact manifest replay."""

    normalized_decision_time = _aware_utc(decision_time)
    normalized_records = tuple(sorted(records, key=lambda record: record.symbol))
    status = _coverage_status(
        requested_exchanges=requested_exchanges,
        unsupported_exchanges=unsupported_exchanges,
    )
    warning_codes = _coverage_warning_codes(
        coverage_status=status,
        unsupported_exchanges=unsupported_exchanges,
    )
    fields: dict[str, object] = {
        "format_version": "expected-universe-snapshot.v1",
        "decision_time": normalized_decision_time,
        "trade_date": trade_date,
        "requested_exchanges": requested_exchanges,
        "covered_exchanges": covered_exchanges,
        "unsupported_exchanges": unsupported_exchanges,
        "open_exchanges": open_exchanges,
        "coverage_status": status,
        "full_a_share": status is UniverseCoverageStatus.FULL_A_SHARE,
        "coverage_policy": CURRENT_EXPECTED_UNIVERSE_COVERAGE_POLICY,
        "security_master_version": security_master_version,
        "calendar_version": calendar_version,
        "records": normalized_records,
        "symbols": tuple(record.symbol for record in normalized_records),
        "universe_count": len(normalized_records),
        "warning_codes": warning_codes,
    }
    universe_hash = _expected_universe_hash_from_fields(fields)
    snapshot = ExpectedUniverseSnapshot(
        format_version="expected-universe-snapshot.v1",
        decision_time=normalized_decision_time,
        trade_date=trade_date,
        requested_exchanges=requested_exchanges,
        covered_exchanges=covered_exchanges,
        unsupported_exchanges=unsupported_exchanges,
        open_exchanges=open_exchanges,
        coverage_status=status,
        full_a_share=status is UniverseCoverageStatus.FULL_A_SHARE,
        coverage_policy=CURRENT_EXPECTED_UNIVERSE_COVERAGE_POLICY,
        security_master_version=security_master_version,
        calendar_version=calendar_version,
        records=normalized_records,
        symbols=tuple(record.symbol for record in normalized_records),
        universe_count=len(normalized_records),
        warning_codes=warning_codes,
        universe_hash=universe_hash,
    )
    _require_sha256(
        security_master_manifest_sha256,
        field_name="security_master_manifest_sha256",
    )
    _require_sha256(calendar_manifest_sha256, field_name="calendar_manifest_sha256")
    snapshot._manifest_attestation = _SnapshotAttestation(
        snapshot_sha256=_snapshot_sha256(snapshot),
        security_master_manifest_sha256=security_master_manifest_sha256,
        calendar_manifest_sha256=calendar_manifest_sha256,
    )
    return snapshot


def _coverage_status(
    *,
    requested_exchanges: tuple[Exchange, ...],
    unsupported_exchanges: tuple[Exchange, ...],
) -> UniverseCoverageStatus:
    if unsupported_exchanges:
        return UniverseCoverageStatus.DEGRADED
    if requested_exchanges == _ALL_A_SHARE_EXCHANGES:
        return UniverseCoverageStatus.FULL_A_SHARE
    return UniverseCoverageStatus.SCOPED


def _coverage_warning_codes(
    *,
    coverage_status: UniverseCoverageStatus,
    unsupported_exchanges: tuple[Exchange, ...],
) -> tuple[str, ...]:
    if coverage_status is UniverseCoverageStatus.FULL_A_SHARE:
        return ()
    if coverage_status is UniverseCoverageStatus.SCOPED:
        return ("EXPECTED_UNIVERSE_SCOPED_COVERAGE",)
    return tuple(
        f"EXPECTED_UNIVERSE_UNSUPPORTED_EXCHANGE:{exchange.value}"
        for exchange in unsupported_exchanges
    )


def _coverage_policy_hash(
    *,
    format_version: str,
    supported_exchanges: tuple[Exchange, ...],
    unsupported_exchanges: tuple[Exchange, ...],
) -> str:
    return _sha256_json(
        {
            "format_version": format_version,
            "supported_exchanges": tuple(item.value for item in supported_exchanges),
            "unsupported_exchanges": tuple(item.value for item in unsupported_exchanges),
        }
    )


def _expected_universe_hash(snapshot: ExpectedUniverseSnapshot) -> str:
    return _expected_universe_hash_from_fields(
        snapshot.model_dump(mode="python", exclude={"universe_hash"})
    )


def _expected_universe_hash_from_fields(fields: dict[str, object]) -> str:
    payload = dict(fields)
    payload.pop("universe_hash", None)
    return _sha256_json(_canonical_json_value(payload))


def _snapshot_sha256(snapshot: ExpectedUniverseSnapshot) -> str:
    return _sha256_json(snapshot.model_dump(mode="json", exclude_none=False))


def _canonical_json_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return _canonical_json_value(value.model_dump(mode="python", exclude_none=False))
    if isinstance(value, dict):
        return {
            str(key): _canonical_json_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (tuple, list)):
        return tuple(_canonical_json_value(item) for item in value)
    if isinstance(value, datetime):
        return _aware_utc(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, StrEnum):
        return value.value
    return value


def _sha256_json(value: object) -> str:
    payload = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return value.astimezone(UTC)


def _require_canonical_exchanges(
    value: tuple[Exchange, ...],
    *,
    field_name: str,
) -> None:
    if any(not isinstance(exchange, Exchange) for exchange in value):
        raise ValueError(f"{field_name} must contain only Exchange values")
    if value != tuple(sorted(set(value), key=lambda item: item.value)):
        raise ValueError(f"{field_name} must be sorted and unique")


def _require_sha256(value: str, *, field_name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{field_name} must be lower-case SHA-256")


_CURRENT_POLICY_FORMAT: Literal["expected-universe-coverage-policy.v1"] = (
    "expected-universe-coverage-policy.v1"
)
CURRENT_EXPECTED_UNIVERSE_COVERAGE_POLICY = ExpectedUniverseCoveragePolicy(
    format_version=_CURRENT_POLICY_FORMAT,
    supported_exchanges=(Exchange.SSE, Exchange.SZSE),
    unsupported_exchanges=(Exchange.BSE,),
    policy_hash=_coverage_policy_hash(
        format_version=_CURRENT_POLICY_FORMAT,
        supported_exchanges=(Exchange.SSE, Exchange.SZSE),
        unsupported_exchanges=(Exchange.BSE,),
    ),
)


__all__ = [
    "CURRENT_EXPECTED_UNIVERSE_COVERAGE_POLICY",
    "ExpectedUniverseCoveragePolicy",
    "ExpectedUniverseSnapshot",
    "UniverseCoverageStatus",
]
