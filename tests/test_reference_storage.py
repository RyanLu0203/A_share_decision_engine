from __future__ import annotations

from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)
from ashare_decision_engine.data.trading_calendar import (
    TradingSessionRecord,
    derive_open_session_links,
    reconcile_trading_calendars,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.reference import (
    load_industry_taxonomy,
    load_security_master_history,
    load_trading_calendar,
    publish_industry_taxonomy,
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import SilverStorageError, SilverWriteContext


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _pit(day: date, *, provider: str = "fixture") -> PITMetadata:
    timestamp = datetime.combine(day, time(), tzinfo=UTC)
    return PITMetadata(
        event_time=timestamp,
        available_at=timestamp,
        observed_at=timestamp,
        ingested_at=timestamp,
        provider=provider,
        ingestion_run_id=f"run-{provider}",
    )


def _context(*providers: str) -> SilverWriteContext:
    names = providers or ("fixture",)
    return SilverWriteContext(
        run_ids=tuple(f"run-{name}" for name in names),
        providers=names,
        request_fingerprints=tuple(f"request-{name}" for name in names),
        source_schema_fingerprints=tuple(f"schema-{name}" for name in names),
        code_commit="commit-abc",
        config_hash="config-abc",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )


def test_security_master_typed_publish_and_replay(tmp_path: Path) -> None:
    record = SecurityMasterRecord(
        symbol="600000.SH",
        provider_symbols=(ProviderSymbol(provider="fixture", symbol="600000.SH"),),
        exchange=Exchange.SSE,
        board=Board.MAIN,
        list_date=date(2020, 1, 1),
        effective_name="示例银行",
        listing_status=ListingStatus.LISTED,
        risk_warning_status=RiskWarningStatus.NORMAL,
        lot_size=100,
        effective_from=date(2020, 1, 1),
        pit=_pit(date(2020, 1, 1)),
    )

    published = publish_security_master_history(
        layout=_layout(tmp_path),
        records=(record,),
        context=_context(),
    )
    replayed = load_security_master_history(
        published.manifest_path,
        expected_manifest_sha256=published.manifest_sha256,
    )

    assert replayed == (record,)
    assert published.manifest.table == "security_master_history"


def test_invalid_security_history_never_publishes(tmp_path: Path) -> None:
    with pytest.raises(SilverStorageError, match="RED"):
        publish_security_master_history(
            layout=_layout(tmp_path),
            records=(),
            context=_context(),
        )


def test_reconciled_calendar_typed_publish_retains_amber_lineage(tmp_path: Path) -> None:
    raw = (
        TradingSessionRecord(
            exchange=Exchange.SSE,
            session_date=date(2026, 9, 5),
            is_open=False,
            rule_version="cn-cash-v1",
            pit=_pit(date(2026, 9, 5), provider="tushare"),
        ),
        TradingSessionRecord(
            exchange=Exchange.SSE,
            session_date=date(2026, 9, 6),
            is_open=True,
            open_time=time(9, 30),
            close_time=time(15),
            rule_version="cn-cash-v1",
            pit=_pit(date(2026, 9, 6), provider="tushare"),
        ),
    )
    primary = derive_open_session_links(raw)
    reconciled = reconcile_trading_calendars(
        primary,
        None,
        start_date=date(2026, 9, 5),
        end_date=date(2026, 9, 6),
        exchanges=(Exchange.SSE,),
    )

    published = publish_trading_calendar(
        layout=_layout(tmp_path),
        records=reconciled.records,
        quality_report=reconciled.report,
        start_date=date(2026, 9, 5),
        end_date=date(2026, 9, 6),
        exchanges=(Exchange.SSE,),
        context=_context("tushare"),
    )

    assert load_trading_calendar(published.manifest_path) == reconciled.records
    assert published.manifest.quality.status.value == "amber"
    assert published.manifest.quality.issue_codes == ("calendar.fallback_unavailable",)


def test_industry_taxonomy_typed_publish_and_replay(tmp_path: Path) -> None:
    parent = IndustryTaxonomyNode(
        taxonomy="CITIC",
        taxonomy_version="2026",
        level=1,
        industry_code="10",
        industry_name="金融",
        effective_from=date(2026, 1, 1),
        pit=_pit(date(2026, 1, 1)),
    )
    child = IndustryTaxonomyNode(
        taxonomy="CITIC",
        taxonomy_version="2026",
        level=2,
        industry_code="1010",
        industry_name="银行",
        parent_industry_code="10",
        effective_from=date(2026, 1, 1),
        pit=_pit(date(2026, 1, 1)),
    )

    published = publish_industry_taxonomy(
        layout=_layout(tmp_path),
        nodes=(child, parent),
        context=_context(),
    )
    replayed = load_industry_taxonomy(published.manifest_path)

    assert replayed == (parent, child)
    assert published.manifest.dataset.value == "industry_taxonomy"
