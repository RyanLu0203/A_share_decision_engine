"""Pure normalizers for accepted AKShare reference-data projections."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime

from ashare_decision_engine.data.contracts import DatasetName, ProviderResult
from ashare_decision_engine.data.normalizers.common import (
    CurrentSecurityIdentityObservation,
    NormalizationError,
    NormalizedBatch,
    parse_nonempty_text,
    require_aware_utc,
    require_unique,
    validate_source_batch,
)
from ashare_decision_engine.data.security_master import Exchange

AKSHARE_CODE_NAME_COLUMNS = frozenset({"code", "name"})

_AKSHARE_CODE = re.compile(r"^\d{6}$")
_SUFFIX_BY_EXCHANGE = {
    Exchange.SSE: "SH",
    Exchange.SZSE: "SZ",
    Exchange.BSE: "BJ",
}
_AKSHARE_CODE_NAME_SOURCE_SCHEMA_VERSION = "akshare.stock_info_a_code_name.current.source.v1"


def normalize_akshare_symbol(code: object, exchange: Exchange) -> str:
    """Add an explicit caller-supplied exchange to an exact six-digit code."""

    if not isinstance(code, str) or _AKSHARE_CODE.fullmatch(code) is None:
        raise NormalizationError("AKShare code must be an exact six-digit string")
    if not isinstance(exchange, Exchange):
        raise NormalizationError("AKShare exchange must be an explicit Exchange")
    return f"{code}.{_SUFFIX_BY_EXCHANGE[exchange]}"


def normalize_akshare_current_identities(
    result: ProviderResult,
    *,
    exchange_by_code: Mapping[str, Exchange],
    ingested_at: datetime | None = None,
) -> NormalizedBatch[CurrentSecurityIdentityObservation]:
    """Normalize ``stock_info_a_code_name`` as a current-only cross-check.

    AKShare supplies six-digit codes without an exchange. Every observed code
    must have one exact caller-supplied exchange binding. No numeric-prefix
    heuristic is permitted, and these observations cannot seed historical
    security-master membership.
    """

    fingerprint = validate_source_batch(
        result,
        provider="akshare",
        dataset=DatasetName.SECURITY_MASTER,
        source_schema_version=_AKSHARE_CODE_NAME_SOURCE_SCHEMA_VERSION,
        columns=AKSHARE_CODE_NAME_COLUMNS,
    )
    normalized_ingested_at = require_aware_utc(
        result.observed_at if ingested_at is None else ingested_at,
        field_name="ingested_at",
    )
    codes = tuple(
        _require_code(row["code"], row_index=index) for index, row in enumerate(result.rows)
    )
    require_unique(codes, field_name="AKShare codes")
    _validate_exchange_bindings(codes, exchange_by_code)

    observations = tuple(
        CurrentSecurityIdentityObservation(
            symbol=normalize_akshare_symbol(code, exchange_by_code[code]),
            provider_symbol=code,
            exchange=exchange_by_code[code],
            observed_name=parse_nonempty_text(
                row["name"],
                field_name=f"rows[{index}].name",
            ),
            provider="akshare",
            observed_at=result.observed_at,
            ingested_at=normalized_ingested_at,
            request_id=result.request_id,
        )
        for index, (code, row) in enumerate(zip(codes, result.rows, strict=True))
    )
    return NormalizedBatch.from_provider_result(
        result,
        schema_fingerprint=fingerprint,
        records=tuple(sorted(observations, key=lambda item: item.symbol)),
    )


def _require_code(value: object, *, row_index: int) -> str:
    if not isinstance(value, str) or _AKSHARE_CODE.fullmatch(value) is None:
        raise NormalizationError(f"rows[{row_index}].code must be an exact six-digit string")
    return value


def _validate_exchange_bindings(
    codes: tuple[str, ...],
    exchange_by_code: Mapping[str, Exchange],
) -> None:
    for key, value in exchange_by_code.items():
        if not isinstance(key, str) or not isinstance(value, Exchange):
            raise NormalizationError(
                "exchange_by_code must map exact string codes to Exchange values"
            )
    expected = set(codes)
    actual = set(exchange_by_code)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise NormalizationError(
            f"exchange_by_code must exactly cover observed codes; missing={missing}, extra={extra}"
        )


__all__ = [
    "AKSHARE_CODE_NAME_COLUMNS",
    "normalize_akshare_current_identities",
    "normalize_akshare_symbol",
]
