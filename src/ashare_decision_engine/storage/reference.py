"""Typed publication and replay for effective-dated reference/dimension data."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from pathlib import Path

from ashare_decision_engine.data.industry_membership import (
    IndustryMembershipRecord,
    validate_industry_membership_history,
)
from ashare_decision_engine.data.industry_taxonomy import (
    IndustryTaxonomyNode,
    validate_industry_taxonomy,
)
from ashare_decision_engine.data.market_rules import (
    MarketRuleHistoryRecord,
    PriceLimitEventEffect,
    PriceTickRoundingMode,
    SecurityTradingEventRecord,
    SecurityTradingEventType,
    validate_market_rule_history,
    validate_security_trading_event_history,
)
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    RiskWarningStatus,
    SecurityMasterRecord,
    validate_security_master_history,
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    validate_calendar_coverage,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.silver import (
    INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
    INDUSTRY_TAXONOMY_SPEC,
    MARKET_RULE_HISTORY_SPEC,
    SECURITY_MASTER_HISTORY_SPEC,
    SECURITY_TRADING_EVENT_HISTORY_SPEC,
    TRADING_CALENDAR_SPEC,
    PublishedSilverDataset,
    SilverWriteContext,
    load_reference_dataset,
    publish_reference_dataset,
)


def publish_security_master_history(
    *,
    layout: LakeLayout,
    records: Iterable[SecurityMasterRecord],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish one immutable full security-master version."""

    materialized = tuple(records)
    quality = validate_security_master_history(materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=SECURITY_MASTER_HISTORY_SPEC,
        rows=_model_rows(materialized),
        quality_report=quality,
        context=context,
    )


def load_security_master_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[SecurityMasterRecord, ...]:
    """Replay, reconstruct, and revalidate a manifest-pinned security master."""

    table = load_reference_dataset(
        manifest_path,
        SECURITY_MASTER_HISTORY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(SecurityMasterRecord.model_validate(row) for row in table.to_pylist())
    validate_security_master_history(records).raise_for_errors()
    return records


def publish_trading_calendar(
    *,
    layout: LakeLayout,
    records: Iterable[TradingSessionRecord],
    quality_report: QualityReport,
    start_date: date,
    end_date: date,
    exchanges: Iterable[Exchange],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Revalidate coverage, then publish reconciled calendar rows and evidence."""

    materialized = tuple(records)
    requested_exchanges = tuple(exchanges)
    validation = validate_calendar_coverage(
        materialized,
        start_date=start_date,
        end_date=end_date,
        exchanges=requested_exchanges,
    )
    validation.raise_for_errors()
    if quality_report.dataset is not TRADING_CALENDAR_SPEC.dataset:
        raise ValueError("calendar quality report has the wrong dataset")
    if quality_report.row_count != len(materialized):
        raise ValueError("calendar quality report row_count does not match records")
    return publish_reference_dataset(
        layout=layout,
        spec=TRADING_CALENDAR_SPEC,
        rows=_model_rows(materialized),
        quality_report=quality_report,
        context=context,
    )


def load_trading_calendar(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[TradingSessionRecord, ...]:
    """Replay and reconstruct a manifest-pinned canonical calendar."""

    table = load_reference_dataset(
        manifest_path,
        TRADING_CALENDAR_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    return tuple(TradingSessionRecord.model_validate(row) for row in table.to_pylist())


def publish_industry_taxonomy(
    *,
    layout: LakeLayout,
    nodes: Iterable[IndustryTaxonomyNode],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish taxonomy nodes without current-only memberships."""

    materialized = tuple(nodes)
    quality = validate_industry_taxonomy(materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=INDUSTRY_TAXONOMY_SPEC,
        rows=_model_rows(materialized),
        quality_report=quality,
        context=context,
    )


def load_industry_taxonomy(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[IndustryTaxonomyNode, ...]:
    """Replay, reconstruct, and revalidate pinned taxonomy nodes."""

    table = load_reference_dataset(
        manifest_path,
        INDUSTRY_TAXONOMY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    nodes = tuple(IndustryTaxonomyNode.model_validate(row) for row in table.to_pylist())
    validate_industry_taxonomy(nodes).raise_for_errors()
    return nodes


def publish_industry_membership_history(
    *,
    layout: LakeLayout,
    records: Iterable[IndustryMembershipRecord],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish source-backed effective-dated memberships."""

    materialized = tuple(records)
    quality = validate_industry_membership_history(materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
        rows=_model_rows(materialized),
        quality_report=quality,
        context=context,
    )


def load_industry_membership_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[IndustryMembershipRecord, ...]:
    """Replay, reconstruct, and revalidate manifest-pinned memberships."""

    table = load_reference_dataset(
        manifest_path,
        INDUSTRY_MEMBERSHIP_HISTORY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(
        IndustryMembershipRecord.model_validate(row) for row in table.to_pylist()
    )
    validate_industry_membership_history(records).raise_for_errors()
    return records


def publish_market_rule_history(
    *,
    layout: LakeLayout,
    records: Iterable[MarketRuleHistoryRecord],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish one immutable full market-rule history."""

    materialized = tuple(records)
    quality = validate_market_rule_history(materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=MARKET_RULE_HISTORY_SPEC,
        rows=_model_rows(materialized),
        quality_report=quality,
        context=context,
    )


def load_market_rule_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[MarketRuleHistoryRecord, ...]:
    """Replay, reconstruct, and revalidate a manifest-pinned rule history."""

    table = load_reference_dataset(
        manifest_path,
        MARKET_RULE_HISTORY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(_market_rule_record(row) for row in table.to_pylist())
    validate_market_rule_history(records).raise_for_errors()
    return records


def publish_security_trading_event_history(
    *,
    layout: LakeLayout,
    records: Iterable[SecurityTradingEventRecord],
    context: SilverWriteContext,
) -> PublishedSilverDataset:
    """Validate and publish one immutable full security-event history."""

    materialized = tuple(records)
    quality = validate_security_trading_event_history(materialized)
    return publish_reference_dataset(
        layout=layout,
        spec=SECURITY_TRADING_EVENT_HISTORY_SPEC,
        rows=_model_rows(materialized),
        quality_report=quality,
        context=context,
    )


def load_security_trading_event_history(
    manifest_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> tuple[SecurityTradingEventRecord, ...]:
    """Replay, reconstruct, and revalidate manifest-pinned security events."""

    table = load_reference_dataset(
        manifest_path,
        SECURITY_TRADING_EVENT_HISTORY_SPEC,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    records = tuple(_security_trading_event_record(row) for row in table.to_pylist())
    validate_security_trading_event_history(records).raise_for_errors()
    return records


def _market_rule_record(row: dict[str, object]) -> MarketRuleHistoryRecord:
    values = dict(row)
    values["exchange"] = Exchange(str(values["exchange"]))
    values["board"] = Board(str(values["board"]))
    values["risk_warning_status"] = RiskWarningStatus(str(values["risk_warning_status"]))
    values["rounding_mode"] = PriceTickRoundingMode(str(values["rounding_mode"]))
    return MarketRuleHistoryRecord.model_validate(values)


def _security_trading_event_record(
    row: dict[str, object],
) -> SecurityTradingEventRecord:
    values = dict(row)
    values["event_type"] = SecurityTradingEventType(str(values["event_type"]))
    values["price_limit_effect"] = PriceLimitEventEffect(str(values["price_limit_effect"]))
    return SecurityTradingEventRecord.model_validate(values)


def _model_rows(records: Iterable[object]) -> tuple[dict[str, object], ...]:
    rows: list[dict[str, object]] = []
    for record in records:
        model_dump = getattr(record, "model_dump", None)
        if not callable(model_dump):
            raise TypeError("reference records must be validated Pydantic models")
        row = model_dump(mode="python")
        if not isinstance(row, dict):
            raise TypeError("reference record did not produce a canonical mapping")
        rows.append(row)
    return tuple(rows)


__all__ = [
    "load_industry_membership_history",
    "load_industry_taxonomy",
    "load_market_rule_history",
    "load_security_master_history",
    "load_security_trading_event_history",
    "load_trading_calendar",
    "publish_industry_membership_history",
    "publish_industry_taxonomy",
    "publish_market_rule_history",
    "publish_security_master_history",
    "publish_security_trading_event_history",
    "publish_trading_calendar",
]
