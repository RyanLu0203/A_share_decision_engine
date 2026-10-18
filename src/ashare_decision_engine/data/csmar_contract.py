"""Versioned core-field audit. Passing it never promotes a CSMAR P2 dataset."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.csmar import MAPPING
from ashare_decision_engine.data.providers.csmar import FIELDS

MANUAL_URL = "https://file.csmar.com/group1/M00/AA/99/CuIKV2XAnKiABeLbAB4nDGC5Ano840.pdf"
MANUAL_SHA256 = "3f880576c95b033f01075c27783c658fc993788d3350ba31f193acdcb55c7c14"
# Vendor manual, PDF page 24, table TRD_Dalyr. A-share scope only.
UNITS = {"Opnprc": "CNY/share", "Hiprc": "CNY/share", "Loprc": "CNY/share",
         "Clsprc": "CNY/share", "Dnshrtrd": "share", "Dnvaltrd": "CNY"}


class ContractEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["csmar.contract-evidence.v1"] = "csmar.contract-evidence.v1"
    batch_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    profile: Literal["csmar.TRD_Dalyr.research-observation.v1"] = "csmar.TRD_Dalyr.research-observation.v1"
    capture_started_at: AwareDatetime
    observed_at: AwareDatetime
    schema_fields: dict[str, str]
    request_metadata: dict[str, str]
    source_count: StrictInt | None = Field(default=None, ge=0, le=31)
    expanded_end: date | None = None
    expanded_count: StrictInt | None = Field(default=None, ge=0, le=31)
    manual_sha256: str = MANUAL_SHA256

    @field_validator("manual_sha256")
    @classmethod
    def pinned_manual(cls, value: str) -> str:
        if value != MANUAL_SHA256:
            raise ValueError("unaccepted unit dictionary version")
        return value

    @field_validator("capture_started_at", "observed_at")
    @classmethod
    def utc_clock(cls, value: datetime) -> datetime:
        if value.utcoffset() != UTC.utcoffset(value) or value > datetime.now(UTC):
            raise ValueError("invalid observation clock")
        return value

    @model_validator(mode="after")
    def ordered_capture(self) -> ContractEvidence:
        if self.capture_started_at > self.observed_at:
            raise ValueError("capture clocks out of order")
        return self


def evaluate_contract(
    evidence: ContractEvidence, mapped: list[dict[str, Any]], *, evidence_sha256: str,
) -> dict[str, Any]:
    if not mapped:
        raise ValueError("empty observed batch")
    expected_types = {field: "varchar" if field in {"Stkcd", "Trddt"} else "decimal"
                      for field in FIELDS}
    precision_failures = 0
    economics_failures = 0
    with localcontext() as context:
        context.prec = 40
        for row in mapped:
            try:
                precise = all(row[canonical] == row[canonical].quantize(
                    Decimal(1) if native == "Dnshrtrd" else Decimal("0.001"))
                    for native, canonical in MAPPING.items())
            except InvalidOperation:
                precise = False
            precision_failures += not precise
            volume, amount = row["volume_shares"], row["amount_cny"]
            valid = (volume == 0) == (amount == 0)
            if volume > 0:
                # Same 10 CNY rounding tolerance as daily_bar.v1; never alter a value.
                valid = valid and (row["low_cny"] * volume - Decimal(10) <= amount
                                   <= row["high_cny"] * volume + Decimal(10))
            economics_failures += not valid
    checks: list[dict[str, Any]] = [
        {"check": "SOURCE_REPLAY", "status": "PASS"},
        {"check": "CORE_FIELD_SCHEMA", "status": "PASS" if evidence.schema_fields == expected_types else "FAIL"},
        {"check": "DOCUMENTED_A_SHARE_UNITS", "status": "PASS"},
        {"check": "DOCUMENTED_NUMERIC_PRECISION", "status": "FAIL" if precision_failures else "PASS", "failed_rows": precision_failures},
        {"check": "TURNOVER_PRICE_CONSISTENCY", "status": "FAIL" if economics_failures else "PASS", "failed_rows": economics_failures},
        {"check": "PROVIDER_QUERY_COUNT", "status": "NOT_CHECKED" if evidence.source_count is None else "PASS" if evidence.source_count == len(mapped) else "FAIL"},
        {"check": "QUERY_ENDPOINT_SEMANTICS", "status": "NOT_CHECKED"},
        {"check": "INDEPENDENT_CALENDAR_AND_SUSPENSION_COVERAGE", "status": "NOT_CHECKED"},
        {"check": "HISTORICAL_PUBLICATION_CLOCK", "status": "NOT_CHECKED"},
        {"check": "PRE_CLOSE_ADJUSTMENT_REFERENCE_AND_P2_COMMIT", "status": "NOT_CHECKED"},
    ]
    dates = sorted({row["trade_date"].isoformat() for row in mapped})
    return {
        "contract_version": "csmar.daily-contract-audit.v1", "batch_id": evidence.batch_id,
        "source_sha256": evidence.source_sha256, "evidence_sha256": evidence_sha256,
        "checked_at": datetime.now(UTC).isoformat(), "capture_completed_at": evidence.observed_at.isoformat(),
        "capture_started_at": evidence.capture_started_at.isoformat(),
        "status": "BLOCKED", "core_checks_passed": not any(c["status"] == "FAIL" for c in checks)
        and (not evidence.request_metadata or evidence.source_count is not None),
        "row_count": len(mapped), "returned_dates": dates,
        "request_metadata": evidence.request_metadata, "source_count": evidence.source_count,
        "expanded_end": evidence.expanded_end.isoformat() if evidence.expanded_end else None,
        "expanded_count": evidence.expanded_count,
        "requested_end_returned": evidence.request_metadata.get("end") in dates if evidence.request_metadata else None,
        "manual": {"url": MANUAL_URL, "sha256": MANUAL_SHA256, "pdf_page": 24},
        "documented_units": UNITS, "checks": checks,
        "policy_use_authorized": False, "actionable": False,
    }
