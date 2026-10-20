from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_rules import (
    MarketRuleHistoryRecord,
    PriceLimitEventEffect,
    PriceTickRoundingMode,
    SecurityTradingEventRecord,
    SecurityTradingEventType,
)
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    RiskWarningStatus,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestIntegrityError
from ashare_decision_engine.storage.reference import (
    load_market_rule_history,
    load_security_trading_event_history,
    publish_market_rule_history,
    publish_security_trading_event_history,
)
from ashare_decision_engine.storage.silver import (
    MARKET_RULE_HISTORY_SPEC,
    SECURITY_TRADING_EVENT_HISTORY_SPEC,
    SilverStorageError,
    SilverWriteContext,
)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _context(*, run_id: str = "run-rule-001", hour: int = 8) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(run_id,),
        providers=("fixture",),
        request_fingerprints=(f"request-{run_id}",),
        source_schema_fingerprints=("fixture-market-rules-source.v1",),
        code_commit="commit-fixture",
        config_hash="config-fixture",
        created_at=datetime(2026, 9, 2, hour, tzinfo=UTC),
    )


def _pit(
    day: date,
    *,
    run_id: str,
    source_record_id: str,
) -> PITMetadata:
    event_time = datetime.combine(day, time(8), tzinfo=UTC)
    return PITMetadata(
        event_time=event_time,
        available_at=event_time + timedelta(minutes=1),
        observed_at=event_time + timedelta(minutes=2),
        ingested_at=event_time + timedelta(minutes=3),
        provider="fixture",
        source_record_id=source_record_id,
        source_updated_at=event_time + timedelta(seconds=30),
        revision_id="revision-1",
        ingestion_run_id=run_id,
    )


def _rule(**overrides: Any) -> MarketRuleHistoryRecord:
    values: dict[str, Any] = {
        "exchange": Exchange.SSE,
        "board": Board.MAIN,
        "risk_warning_status": RiskWarningStatus.NORMAL,
        "upper_limit_ratio": Decimal("0.123456789012345678"),
        "lower_limit_ratio": Decimal("0.100000000000000000"),
        "tick_size": Decimal("0.010000000000000000"),
        "minimum_limit_ticks": 1,
        "minimum_price": Decimal("0.010000000000000000"),
        "rounding_mode": PriceTickRoundingMode.HALF_UP,
        "effective_from": date(2026, 1, 1),
        "effective_to": date(2026, 6, 1),
        "source_document_reference": "fixture://market-rule/sse-main-normal-v1",
        "pit": _pit(
            date(2026, 1, 1),
            run_id="run-rule-sse",
            source_record_id="rule-sse-main-normal",
        ),
    }
    values.update(overrides)
    return MarketRuleHistoryRecord(**values)


def _event(**overrides: Any) -> SecurityTradingEventRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "event_type": SecurityTradingEventType.INITIAL_LISTING,
        "event_date": date(2026, 2, 1),
        "effective_from": date(2026, 2, 1),
        "effective_to": date(2026, 2, 2),
        "price_limit_effect": PriceLimitEventEffect.NO_PRICE_LIMIT,
        "source_document_reference": "fixture://security-event/600000-initial-listing",
        "pit": _pit(
            date(2026, 2, 1),
            run_id="run-event-sse",
            source_record_id="event-600000-initial-listing",
        ),
    }
    values.update(overrides)
    return SecurityTradingEventRecord(**values)


def test_market_rule_history_exact_sorted_idempotent_roundtrip(tmp_path: Path) -> None:
    sse = _rule()
    szse = _rule(
        exchange=Exchange.SZSE,
        board=Board.CHINEXT,
        risk_warning_status=RiskWarningStatus.ST,
        upper_limit_ratio=Decimal("0.200000000000000000"),
        lower_limit_ratio=Decimal("0.150000000000000000"),
        rounding_mode=PriceTickRoundingMode.HALF_EVEN,
        effective_from=date(2026, 2, 1),
        effective_to=None,
        source_document_reference="fixture://market-rule/szse-chinext-st-v1",
        pit=_pit(
            date(2026, 2, 1),
            run_id="run-rule-szse",
            source_record_id="rule-szse-chinext-st",
        ),
    )
    layout = _layout(tmp_path)

    first = publish_market_rule_history(
        layout=layout,
        records=(szse, sse),
        context=_context(),
    )
    second = publish_market_rule_history(
        layout=layout,
        records=(sse, szse),
        context=_context(run_id="run-rule-002", hour=9),
    )
    replayed = load_market_rule_history(
        first.manifest_path,
        expected_manifest_sha256=first.manifest_sha256,
    )

    assert replayed == (sse, szse)
    assert first.created is True
    assert second.created is False
    assert second.manifest_sha256 == first.manifest_sha256
    assert replayed[0].exchange is Exchange.SSE
    assert replayed[0].board is Board.MAIN
    assert replayed[0].risk_warning_status is RiskWarningStatus.NORMAL
    assert replayed[0].rounding_mode is PriceTickRoundingMode.HALF_UP
    assert replayed[0].upper_limit_ratio.as_tuple() == sse.upper_limit_ratio.as_tuple()
    assert replayed[0].pit == sse.pit
    assert MARKET_RULE_HISTORY_SPEC.arrow_schema.field("upper_limit_ratio").type == pa.decimal128(
        38,
        18,
    )
    assert MARKET_RULE_HISTORY_SPEC.arrow_schema.metadata == {
        b"canonical_schema": b"market_rule_history.v1",
        b"effective_interval": b"[effective_from,effective_to)",
    }


def test_security_event_exact_sorted_idempotent_roundtrip(tmp_path: Path) -> None:
    sse = _event()
    szse = _event(
        symbol="000001.SZ",
        event_type=SecurityTradingEventType.RELISTING,
        event_date=date(2026, 3, 1),
        effective_from=date(2026, 3, 1),
        effective_to=None,
        source_document_reference="fixture://security-event/000001-relisting",
        pit=_pit(
            date(2026, 3, 1),
            run_id="run-event-szse",
            source_record_id="event-000001-relisting",
        ),
    )
    layout = _layout(tmp_path)

    first = publish_security_trading_event_history(
        layout=layout,
        records=(sse, szse),
        context=_context(run_id="run-event-001"),
    )
    second = publish_security_trading_event_history(
        layout=layout,
        records=(szse, sse),
        context=_context(run_id="run-event-002", hour=9),
    )
    replayed = load_security_trading_event_history(
        first.manifest_path,
        expected_manifest_sha256=first.manifest_sha256,
    )

    assert replayed == (szse, sse)
    assert first.created is True
    assert second.created is False
    assert second.manifest_sha256 == first.manifest_sha256
    assert replayed[0].event_type is SecurityTradingEventType.RELISTING
    assert replayed[0].price_limit_effect is PriceLimitEventEffect.NO_PRICE_LIMIT
    assert replayed[0].effective_to is None
    assert replayed[0].pit == szse.pit
    assert SECURITY_TRADING_EVENT_HISTORY_SPEC.primary_key == (
        "symbol",
        "event_type",
        "event_date",
        "effective_from",
    )


def test_invalid_rule_and_event_histories_never_reach_silver(tmp_path: Path) -> None:
    rule_layout = _layout(tmp_path / "rule")
    with pytest.raises(SilverStorageError, match="RED"):
        publish_market_rule_history(
            layout=rule_layout,
            records=(
                _rule(effective_to=date(2026, 4, 1)),
                _rule(
                    effective_from=date(2026, 3, 1),
                    effective_to=date(2026, 5, 1),
                    source_document_reference="fixture://market-rule/overlap",
                ),
            ),
            context=_context(),
        )
    assert not rule_layout.root.exists()

    event_layout = _layout(tmp_path / "event")
    with pytest.raises(SilverStorageError, match="RED"):
        publish_security_trading_event_history(
            layout=event_layout,
            records=(
                _event(effective_to=date(2026, 2, 5)),
                _event(
                    event_type=SecurityTradingEventType.RELISTING,
                    event_date=date(2026, 2, 2),
                    effective_from=date(2026, 2, 2),
                    effective_to=date(2026, 2, 3),
                    source_document_reference="fixture://security-event/overlap",
                ),
            ),
            context=_context(run_id="run-event-invalid"),
        )
    assert not event_layout.root.exists()


def test_manifest_digest_and_artifact_tamper_fail_replay(tmp_path: Path) -> None:
    wrong_hash_layout = _layout(tmp_path / "wrong-hash")
    wrong_hash = publish_market_rule_history(
        layout=wrong_hash_layout,
        records=(_rule(),),
        context=_context(),
    )
    with pytest.raises(ManifestIntegrityError, match=r"checksum|SHA-256"):
        load_market_rule_history(
            wrong_hash.manifest_path,
            expected_manifest_sha256="0" * 64,
        )

    manifest_layout = _layout(tmp_path / "manifest")
    manifest_tamper = publish_market_rule_history(
        layout=manifest_layout,
        records=(_rule(),),
        context=_context(),
    )
    manifest_tamper.manifest_path.write_bytes(manifest_tamper.manifest_path.read_bytes() + b"\n")
    with pytest.raises(ManifestIntegrityError):
        load_market_rule_history(
            manifest_tamper.manifest_path,
            expected_manifest_sha256=manifest_tamper.manifest_sha256,
        )

    parquet_layout = _layout(tmp_path / "parquet")
    parquet_tamper = publish_security_trading_event_history(
        layout=parquet_layout,
        records=(_event(),),
        context=_context(run_id="run-event-tamper"),
    )
    parquet_tamper.parquet_path.write_bytes(parquet_tamper.parquet_path.read_bytes() + b"tamper")
    with pytest.raises(ManifestIntegrityError, match=r"size mismatch|checksum mismatch"):
        load_security_trading_event_history(parquet_tamper.manifest_path)


def test_decimal_scale_overflow_is_rejected_before_publication(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    too_precise = _rule(upper_limit_ratio=Decimal("0.1234567890123456789"))

    with pytest.raises(SilverStorageError, match="Arrow schema"):
        publish_market_rule_history(
            layout=layout,
            records=(too_precise,),
            context=_context(),
        )

    assert not layout.root.exists()
