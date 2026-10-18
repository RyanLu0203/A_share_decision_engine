from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_rules import (
    MarketRuleHistoryRecord,
    PriceLimitEventEffect,
    PriceTickRoundingMode,
    SecurityTradingEventRecord,
    SecurityTradingEventType,
    resolve_daily_price_limit,
    validate_market_rule_history,
    validate_security_trading_event_history,
)
from ashare_decision_engine.data.quality import DataQualityError, QualityStatus
from ashare_decision_engine.data.security_master import (
    Board,
    Exchange,
    ListingStatus,
    ProviderSymbol,
    RiskWarningStatus,
    SecurityMasterRecord,
)

SESSION_DATE = date(2025, 6, 3)
DECISION_TIME = datetime(2025, 6, 3, 0, 30, tzinfo=UTC)


def _pit(
    *,
    available_at: datetime | None = datetime(2020, 1, 1, tzinfo=UTC),
    run_id: str = "run-market-rules",
) -> PITMetadata:
    return PITMetadata(
        event_time=datetime(2020, 1, 1, tzinfo=UTC),
        available_at=available_at,
        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
        ingested_at=datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
        provider="fixture",
        ingestion_run_id=run_id,
    )


def _security(**overrides: Any) -> SecurityMasterRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "provider_symbols": (ProviderSymbol(provider="fixture", symbol="600000.SH"),),
        "exchange": Exchange.SSE,
        "board": Board.MAIN,
        "list_date": date(2020, 1, 1),
        "effective_name": "示例股份",
        "listing_status": ListingStatus.LISTED,
        "risk_warning_status": RiskWarningStatus.NORMAL,
        "lot_size": 100,
        "effective_from": date(2020, 1, 1),
        "pit": _pit(run_id="run-security"),
    }
    values.update(overrides)
    return SecurityMasterRecord(**values)


def _rule(**overrides: Any) -> MarketRuleHistoryRecord:
    values: dict[str, Any] = {
        "exchange": Exchange.SSE,
        "board": Board.MAIN,
        "risk_warning_status": RiskWarningStatus.NORMAL,
        "upper_limit_ratio": Decimal("0.10"),
        "lower_limit_ratio": Decimal("0.10"),
        "tick_size": Decimal("0.01"),
        "minimum_limit_ticks": 1,
        "minimum_price": Decimal("0.01"),
        "rounding_mode": PriceTickRoundingMode.HALF_UP,
        "effective_from": date(2020, 1, 1),
        "source_document_reference": "fixture://rule/main-normal-v1",
        "pit": _pit(),
    }
    values.update(overrides)
    return MarketRuleHistoryRecord(**values)


def _event(**overrides: Any) -> SecurityTradingEventRecord:
    values: dict[str, Any] = {
        "symbol": "600000.SH",
        "event_type": SecurityTradingEventType.INITIAL_LISTING,
        "event_date": SESSION_DATE,
        "effective_from": SESSION_DATE,
        "effective_to": SESSION_DATE + timedelta(days=1),
        "price_limit_effect": PriceLimitEventEffect.NO_PRICE_LIMIT,
        "source_document_reference": "fixture://event/initial-listing",
        "pit": _pit(run_id="run-event"),
    }
    values.update(overrides)
    return SecurityTradingEventRecord(**values)


def _resolve(
    *,
    security: SecurityMasterRecord | None = None,
    rules: tuple[MarketRuleHistoryRecord, ...] | None = None,
    events: tuple[SecurityTradingEventRecord, ...] = (),
    session_date: date = SESSION_DATE,
    decision_time: datetime = DECISION_TIME,
    reference_price: Decimal = Decimal("10.00"),
):
    return resolve_daily_price_limit(
        session_date,
        security or _security(),
        rules or (_rule(),),
        events,
        decision_time,
        reference_price,
    )


def test_rule_history_uses_half_open_boundaries() -> None:
    boundary = date(2025, 6, 1)
    old = _rule(effective_to=boundary)
    new = _rule(
        upper_limit_ratio=Decimal("0.20"),
        lower_limit_ratio=Decimal("0.20"),
        effective_from=boundary,
        source_document_reference="fixture://rule/main-normal-v2",
    )

    before = _resolve(
        rules=(new, old),
        session_date=boundary - timedelta(days=1),
    )
    at_boundary = _resolve(rules=(old, new), session_date=boundary)

    assert (before.lower_limit_price, before.upper_limit_price) == (
        Decimal("9.00"),
        Decimal("11.00"),
    )
    assert (at_boundary.lower_limit_price, at_boundary.upper_limit_price) == (
        Decimal("8.00"),
        Decimal("12.00"),
    )
    assert before.matched_rule is old
    assert at_boundary.matched_rule is new


def test_explicit_risk_status_selects_rule_without_parsing_security_name() -> None:
    normal = _rule()
    warned = _rule(
        risk_warning_status=RiskWarningStatus.ST,
        upper_limit_ratio=Decimal("0.05"),
        lower_limit_ratio=Decimal("0.05"),
        source_document_reference="fixture://rule/main-warned",
    )
    security = _security(
        effective_name="ordinary-looking-name",
        risk_warning_status=RiskWarningStatus.ST,
    )

    result = _resolve(security=security, rules=(normal, warned))

    assert result.matched_rule is warned
    assert result.upper_limit_price == Decimal("10.50")


def test_name_that_looks_warned_does_not_override_explicit_normal_status() -> None:
    normal = _rule()
    warned = _rule(
        risk_warning_status=RiskWarningStatus.STAR_ST,
        upper_limit_ratio=Decimal("0.03"),
        lower_limit_ratio=Decimal("0.03"),
        source_document_reference="fixture://rule/star-st",
    )

    result = _resolve(
        security=_security(effective_name="*ST-looking-but-not-classification"),
        rules=(warned, normal),
    )

    assert result.matched_rule is normal
    assert result.upper_limit_price == Decimal("11.00")


def test_explicit_event_creates_auditable_no_limit_result_only_in_its_interval() -> None:
    event = _event()

    exempt = _resolve(events=(event,))
    ordinary = _resolve(
        events=(event,),
        session_date=SESSION_DATE + timedelta(days=1),
    )

    assert exempt.is_price_limited is False
    assert exempt.lower_limit_price is None
    assert exempt.upper_limit_price is None
    assert exempt.tick_size is None
    assert exempt.matched_event is event
    assert exempt.matched_rule == _rule()
    assert ordinary.is_price_limited is True
    assert ordinary.matched_event is None


def test_wrong_symbol_event_cannot_exempt_target_security() -> None:
    wrong_symbol = _event(symbol="000001.SZ")

    result = _resolve(events=(wrong_symbol,))

    assert result.is_price_limited is True
    assert result.matched_event is None


def test_half_up_rounding_is_applied_to_arbitrary_tick_units() -> None:
    result = _resolve(reference_price=Decimal("10.05"))

    assert result.lower_limit_price == Decimal("9.05")
    assert result.upper_limit_price == Decimal("11.06")
    assert result.rounding_mode is PriceTickRoundingMode.HALF_UP


def test_minimum_limit_ticks_are_data_driven_after_rounding() -> None:
    rule = _rule(
        upper_limit_ratio=Decimal("0.0001"),
        lower_limit_ratio=Decimal("0.0001"),
        minimum_limit_ticks=2,
    )

    result = _resolve(rules=(rule,))

    assert result.lower_limit_price == Decimal("9.98")
    assert result.upper_limit_price == Decimal("10.02")
    assert result.minimum_limit_ticks == 2


def test_minimum_price_is_a_data_driven_floor() -> None:
    rule = _rule(
        upper_limit_ratio=Decimal("0.90"),
        lower_limit_ratio=Decimal("0.90"),
        minimum_price=Decimal("0.01"),
    )

    result = _resolve(rules=(rule,), reference_price=Decimal("0.02"))

    assert result.lower_limit_price == Decimal("0.01")
    assert result.upper_limit_price == Decimal("0.04")
    assert result.minimum_price == Decimal("0.01")


def test_bse_behavior_comes_only_from_supplied_rule_data() -> None:
    security = _security(
        symbol="920001.BJ",
        provider_symbols=(ProviderSymbol(provider="fixture", symbol="920001.BJ"),),
        exchange=Exchange.BSE,
        board=Board.BSE,
    )
    bse_rule = _rule(
        exchange=Exchange.BSE,
        board=Board.BSE,
        upper_limit_ratio=Decimal("0.37"),
        lower_limit_ratio=Decimal("0.23"),
        source_document_reference="fixture://rule/bse-data-driven",
    )

    result = _resolve(security=security, rules=(bse_rule,))

    assert result.matched_rule is bse_rule
    assert result.lower_limit_price == Decimal("7.70")
    assert result.upper_limit_price == Decimal("13.70")


@pytest.mark.parametrize(
    ("future_field", "expected_code"),
    [
        ("rule", "market_rule.not_available_at_decision_time"),
        ("event", "security_trading_event.not_available_at_decision_time"),
        ("security", "market_rule.security_not_available_at_decision_time"),
    ],
)
def test_future_evidence_fails_closed(future_field: str, expected_code: str) -> None:
    future = DECISION_TIME + timedelta(minutes=1)
    rule = _rule(pit=_pit(available_at=future)) if future_field == "rule" else _rule()
    event = _event(pit=_pit(available_at=future)) if future_field == "event" else None
    security = (
        _security(pit=_pit(available_at=future, run_id="run-security-future"))
        if future_field == "security"
        else _security()
    )

    with pytest.raises(DataQualityError, match=expected_code):
        _resolve(
            security=security,
            rules=(rule,),
            events=(event,) if event is not None else (),
        )


def test_missing_applicable_rule_fails_closed_instead_of_using_another_market() -> None:
    sz_rule = _rule(
        exchange=Exchange.SZSE,
        board=Board.MAIN,
        source_document_reference="fixture://rule/szse-only",
    )

    with pytest.raises(DataQualityError, match=r"market_rule\.applicable_rule_count"):
        _resolve(rules=(sz_rule,))


def test_history_quality_detects_duplicate_overlap_and_missing_availability() -> None:
    first = _rule(effective_to=date(2026, 1, 1))
    overlapping = _rule(
        effective_from=date(2025, 1, 1),
        source_document_reference="fixture://rule/overlap",
    )
    missing = _rule(
        risk_warning_status=RiskWarningStatus.ST,
        pit=_pit(available_at=None),
        source_document_reference="fixture://rule/missing-pit",
    )

    report = validate_market_rule_history((first, first, overlapping, missing))
    codes = {issue.code for issue in report.issues}

    assert report.status is QualityStatus.RED
    assert "market_rule.duplicate_primary_key" in codes
    assert "market_rule.overlapping_effective_interval" in codes
    assert "market_rule.missing_available_at" in codes


def test_event_history_detects_duplicate_overlap_and_missing_availability() -> None:
    first = _event(effective_to=SESSION_DATE + timedelta(days=3))
    overlapping = _event(
        event_type=SecurityTradingEventType.RELISTING,
        effective_from=SESSION_DATE + timedelta(days=1),
        effective_to=SESSION_DATE + timedelta(days=4),
        source_document_reference="fixture://event/overlap",
    )
    missing = _event(
        symbol="000001.SZ",
        pit=_pit(available_at=None, run_id="run-event-missing"),
    )

    report = validate_security_trading_event_history((first, first, overlapping, missing))
    codes = {issue.code for issue in report.issues}

    assert report.status is QualityStatus.RED
    assert "security_trading_event.duplicate_primary_key" in codes
    assert "security_trading_event.overlapping_effective_interval" in codes
    assert "security_trading_event.missing_available_at" in codes


def test_history_validators_defensively_reject_bypassed_invalid_intervals() -> None:
    invalid_rule = _rule().model_copy(update={"effective_to": date(2019, 12, 31)})
    invalid_event = _event().model_copy(update={"effective_to": SESSION_DATE})

    rule_codes = {issue.code for issue in validate_market_rule_history((invalid_rule,)).issues}
    event_codes = {
        issue.code for issue in validate_security_trading_event_history((invalid_event,)).issues
    }

    assert "market_rule.invalid_values_or_interval" in rule_codes
    assert "security_trading_event.invalid_effective_interval" in event_codes


@pytest.mark.parametrize(
    ("factory", "overrides", "message"),
    [
        (_rule, {"effective_to": date(2020, 1, 1)}, "later than effective_from"),
        (_event, {"effective_to": SESSION_DATE}, "later than effective_from"),
        (
            _event,
            {"event_date": SESSION_DATE + timedelta(days=1)},
            "event_date cannot be later than effective_from",
        ),
        (_rule, {"lower_limit_ratio": Decimal("1")}, "less than 1"),
        (_rule, {"minimum_limit_ticks": 0}, "greater than 0"),
        (_rule, {"minimum_price": Decimal("0.015")}, "aligned to tick_size"),
        (_rule, {"board": Board.CHINEXT}, "board is not valid for exchange"),
    ],
)
def test_contracts_reject_unreasonable_rule_or_event_shapes(
    factory: Any,
    overrides: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(pydantic.ValidationError, match=message):
        factory(**overrides)


def test_reference_price_must_be_explicit_finite_decimal_and_tick_aligned() -> None:
    with pytest.raises(ValueError, match="explicit Decimal"):
        _resolve(reference_price=10)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        _resolve(reference_price=Decimal("NaN"))
    with pytest.raises(DataQualityError, match="reference_price_not_tick_aligned"):
        _resolve(reference_price=Decimal("10.005"))
    with pytest.raises(DataQualityError, match="reference_price_below_minimum"):
        _resolve(
            rules=(_rule(minimum_price=Decimal("0.05")),),
            reference_price=Decimal("0.04"),
        )


def test_limited_result_contract_requires_reference_inside_band() -> None:
    result = _resolve()
    invalid = result.model_dump()
    invalid["lower_limit_price"] = Decimal("10.01")

    with pytest.raises(pydantic.ValidationError, match="reference_price within the band"):
        type(result)(**invalid)


def test_resolution_does_not_mutate_or_reorder_inputs() -> None:
    normal = _rule()
    st = _rule(
        risk_warning_status=RiskWarningStatus.ST,
        source_document_reference="fixture://rule/st",
    )
    wrong_symbol = _event(symbol="000001.SZ")
    rules = (st, normal)
    events = (wrong_symbol,)
    before_rules = tuple(record.model_dump_json() for record in rules)
    before_events = tuple(record.model_dump_json() for record in events)

    _resolve(rules=rules, events=events)

    assert rules == (st, normal)
    assert events == (wrong_symbol,)
    assert tuple(record.model_dump_json() for record in rules) == before_rules
    assert tuple(record.model_dump_json() for record in events) == before_events


def test_records_and_result_are_strict_frozen_and_forbid_extra_fields() -> None:
    rule = _rule()
    result = _resolve(rules=(rule,))
    with pytest.raises(pydantic.ValidationError, match="frozen"):
        rule.tick_size = Decimal("0.02")
    with pytest.raises(pydantic.ValidationError, match="frozen"):
        result.upper_limit_price = Decimal("99")
    with pytest.raises(pydantic.ValidationError, match="Extra inputs"):
        _rule(unexpected=True)
    with pytest.raises(pydantic.ValidationError):
        _event(price_limit_effect="NO_PRICE_LIMIT")


def test_naive_decision_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _resolve(decision_time=datetime(2025, 6, 3, 8, 30))
