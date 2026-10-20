"""Verified replay boundary for expected-market-universe snapshots."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.expected_universe import (
    CURRENT_EXPECTED_UNIVERSE_COVERAGE_POLICY,
    ExpectedUniverseSnapshot,
    _create_manifest_attested_snapshot,
)
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import (
    expected_market_universe,
    open_exchanges_at,
)
from ashare_decision_engine.storage.manifest import load_manifest
from ashare_decision_engine.storage.observed_security_master import (
    load_security_master_for_decision,
)
from ashare_decision_engine.storage.reference import (
    load_trading_calendar,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_ALL_A_SHARE_EXCHANGES = tuple(sorted(Exchange, key=lambda item: item.value))


def load_expected_universe_snapshot(
    *,
    security_master_manifest_path: Path,
    security_master_manifest_sha256: str,
    calendar_manifest_path: Path,
    calendar_manifest_sha256: str,
    decision_time: datetime,
    trade_date: date,
    exchanges: Iterable[Exchange] = _ALL_A_SHARE_EXCHANGES,
) -> ExpectedUniverseSnapshot:
    """Replay pinned sources and derive one attested PIT-safe universe.

    Calendar absence is never silently reclassified. The versioned coverage
    policy explicitly marks BSE unsupported in the current implementation;
    every requested supported exchange must still have one available target-day
    calendar row, which the existing calendar query enforces fail-closed.
    """

    _require_sha256(
        security_master_manifest_sha256,
        field_name="security_master_manifest_sha256",
    )
    _require_sha256(calendar_manifest_sha256, field_name="calendar_manifest_sha256")
    if type(trade_date) is not date:
        raise TypeError("trade_date must be an exact date")
    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    if decision_time.astimezone(_SHANGHAI).date() != trade_date:
        raise ValueError("trade_date must equal the Shanghai decision date")

    requested_exchanges = _normalize_exchanges(exchanges)
    policy = CURRENT_EXPECTED_UNIVERSE_COVERAGE_POLICY
    supported = set(policy.supported_exchanges)
    covered_exchanges = tuple(exchange for exchange in requested_exchanges if exchange in supported)
    unsupported_exchanges = tuple(
        exchange for exchange in requested_exchanges if exchange not in supported
    )

    security_manifest = load_manifest(
        security_master_manifest_path,
        expected_sha256=security_master_manifest_sha256,
        verify_files=True,
    )
    if security_manifest.manifest.dataset is not DatasetName.SECURITY_MASTER:
        raise ValueError("security-master manifest has the wrong dataset")
    calendar_manifest = load_manifest(
        calendar_manifest_path,
        expected_sha256=calendar_manifest_sha256,
        verify_files=True,
    )
    if calendar_manifest.manifest.dataset is not DatasetName.TRADING_CALENDAR:
        raise ValueError("calendar manifest has the wrong dataset")

    security_records = load_security_master_for_decision(
        security_master_manifest_path,
        expected_manifest_sha256=security_manifest.sha256,
        decision_time=decision_time,
    )
    calendar_records = load_trading_calendar(
        calendar_manifest_path,
        expected_manifest_sha256=calendar_manifest.sha256,
    )

    if covered_exchanges:
        open_exchanges = open_exchanges_at(
            calendar_records,
            decision_time,
            exchanges=covered_exchanges,
        )
        records = expected_market_universe(
            security_records,
            calendar_records,
            decision_time,
            exchanges=covered_exchanges,
        )
    else:
        open_exchanges = ()
        records = ()

    return _create_manifest_attested_snapshot(
        decision_time=decision_time,
        trade_date=trade_date,
        requested_exchanges=requested_exchanges,
        covered_exchanges=covered_exchanges,
        unsupported_exchanges=unsupported_exchanges,
        open_exchanges=open_exchanges,
        security_master_version=security_manifest.manifest.dataset_version,
        calendar_version=calendar_manifest.manifest.dataset_version,
        records=records,
        security_master_manifest_sha256=security_manifest.sha256,
        calendar_manifest_sha256=calendar_manifest.sha256,
    )


def _normalize_exchanges(exchanges: Iterable[Exchange]) -> tuple[Exchange, ...]:
    materialized = tuple(exchanges)
    if not materialized:
        raise ValueError("exchanges must contain at least one exchange")
    if any(not isinstance(exchange, Exchange) for exchange in materialized):
        raise TypeError("exchanges must contain only Exchange values")
    if len(materialized) != len(set(materialized)):
        raise ValueError("exchanges must not contain duplicates")
    return tuple(sorted(materialized, key=lambda item: item.value))


def _require_sha256(value: str, *, field_name: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{field_name} must be lower-case SHA-256")


__all__ = ["load_expected_universe_snapshot"]
