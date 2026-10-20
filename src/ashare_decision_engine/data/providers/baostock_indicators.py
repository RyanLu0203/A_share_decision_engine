"""Offline native daily indicators bound to an exactly replayed source closure.

The factor receipt is an evidence parent because it already pins the original
17-field quotes, official field documentation and independent calendar. No
indicator is computed from a price, factor, share count or cash distribution.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.baostock_factors import _hash, factor_result
from ashare_decision_engine.data.providers.baostock_observed import DAILY_FIELDS, source_clock

PROFILE = "baostock.observed-daily-indicator-bundle.v1"
SOURCE_SCHEMA = "baostock.sdk17.native-daily-indicators.v1"
FIELD_MAP = (
    ("turn", "turnover_rate_pct"),
    ("peTTM", "pe_ttm"),
    ("pbMRQ", "pb"),
    ("psTTM", "ps_ttm"),
)
UNAVAILABLE_FIELDS = (
    "free_float_turnover_rate_pct",
    "volume_ratio",
    "total_market_cap_cny",
    "circulating_market_cap_cny",
    "total_shares",
    "circulating_shares",
    "free_float_shares",
    "dividend_yield_ttm_pct",
)


_PARENT_KEYS = frozenset(
    {
        "actionable",
        "bar_reference",
        "batch_reference",
        "bronze_reference",
        "bundle_sha256",
        "canonical_factor_rows",
        "canonical_published",
        "code_version",
        "config_sha256",
        "content_sha256",
        "created_at",
        "default_watermark_changed",
        "documents_sha256",
        "exact_price_comparisons",
        "execution_authorized",
        "factor_semantics",
        "format",
        "input_sha256",
        "investor_total_return_attested",
        "market_reference",
        "native_adjusted_verification_rows",
        "native_factor_event_rows",
        "native_quote_driver_rows",
        "normalized_at",
        "normalizer",
        "observed_at",
        "operationally_registered",
        "p3_complete",
        "profile",
        "report_reference",
        "source_acceptance_complete",
        "verification_sha256",
    }
)


def native_number(value: Any, *, nonnegative: bool = False) -> Decimal | None:
    """Exact empty-string null; signed finite valuation multiples, no rounding."""
    if value == "" and type(value) is str:
        return None
    if (
        type(value) is not str
        or len(value) > 48
        or re.fullmatch(r"-?[0-9]+(?:\.[0-9]{1,12})?", value) is None
    ):
        raise ValueError("invalid native daily-indicator number")
    number = Decimal(value)
    if number.copy_abs() >= Decimal("1e12") or (nonnegative and number < 0):
        raise ValueError("native daily-indicator number outside exact Arrow domain")
    return number


def indicator_result(payload: dict[str, Any]) -> ProviderResult:
    if (
        not isinstance(payload, dict)
        or set(payload)
        != {
            "profile",
            "factor_bundle",
            "factor_manifest",
            "factor_reference",
            "observed_at",
            "normalized_at",
            "created_at",
            "code_version",
            "config_sha256",
        }
        or payload["profile"] != PROFILE
        or type(payload["config_sha256"]) is not str
        or re.fullmatch(r"[0-9a-f]{64}", payload["config_sha256"]) is None
        or type(payload["code_version"]) is not str
        or re.fullmatch(r"working-tree\.[0-9a-f]{64}", payload["code_version"]) is None
    ):
        raise ValueError("unaccepted public daily-indicator bundle")
    parent_bundle = payload["factor_bundle"]
    primary = factor_result(parent_bundle)
    observed, normalized, created = (
        source_clock(payload[k]) for k in ("observed_at", "normalized_at", "created_at")
    )
    if not source_clock(parent_bundle["created_at"]) <= observed <= normalized <= created:
        raise ValueError("public daily-indicator clocks reversed")
    parent, ref = payload["factor_manifest"], payload["factor_reference"]
    if (
        not isinstance(parent, dict)
        or set(parent) != _PARENT_KEYS
        or not isinstance(ref, dict)
        or set(ref) != {"path", "sha256"}
        or ref["sha256"] != _hash(parent)
        or ref["path"]
        != f"_metadata/public-factor-normalizations/provider=baostock/normalization_sha256={ref['sha256']}/manifest.json"
        or parent.get("format") != "baostock.observed-public-factors-normalization.v1"
        or parent.get("profile") != parent_bundle["profile"]
        or parent.get("normalizer") != "baostock.sdk17.observed-back-factor.primary-in-scope.v1"
        or parent.get("bundle_sha256") != _hash(parent_bundle)
        or parent.get("bar_reference") != parent_bundle["bar_reference"]
        or parent.get("verification_sha256") != parent_bundle["verification_sha256"]
        or parent.get("documents_sha256") != parent_bundle["documentation"]["sha256"]
        or any(
            parent.get(k) != parent_bundle[k]
            for k in ("observed_at", "normalized_at", "created_at", "code_version", "config_sha256")
        )
        or any(
            type(parent.get(k)) is not int or parent[k] != len(primary.rows)
            for k in ("native_quote_driver_rows", "canonical_factor_rows")
        )
        or parent.get("canonical_published") is not True
        or any(
            parent.get(k) is not False
            for k in (
                "investor_total_return_attested",
                "operationally_registered",
                "default_watermark_changed",
                "source_acceptance_complete",
                "p3_complete",
                "actionable",
                "execution_authorized",
            )
        )
    ):
        raise ValueError("public daily-indicator evidence parent differs")
    for row in primary.rows:
        for native, _ in FIELD_MAP:
            native_number(row[native], nonnegative=native == "turn")
    run_id = "baostock-daily-indicator-" + _hash(payload)
    request = DataRequest(
        dataset=DatasetName.DAILY_INDICATOR,
        request_id=run_id,
        start_date=primary.request.start_date,
        end_date=primary.request.end_date,
        symbols=primary.request.symbols,
        options=payload,
    )
    return ProviderResult(
        provider="baostock",
        dataset=DatasetName.DAILY_INDICATOR,
        request=request,
        request_id=run_id,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed,
        source_columns=DAILY_FIELDS,
        source_schema_version=SOURCE_SCHEMA,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=primary.rows,
        warnings=(
            "EIGHT_CANONICAL_FIELDS_UNAVAILABLE",
            "NATIVE_TURN_IS_PERCENTAGE_POINTS",
            "PCF_NCF_NOT_MAPPED",
            "HISTORICAL_PIT_NOT_ATTESTED",
        ),
    )
