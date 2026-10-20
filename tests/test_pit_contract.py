import json
import math
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pydantic
import pytest

from ashare_decision_engine.data import (
    REQUEST_FINGERPRINT_FORMAT,
    DataRequest,
    DatasetName,
    PITMetadata,
    ProviderHealth,
    ProviderResult,
    SourceHeaderEvidence,
    canonical_request_bytes,
    request_fingerprint,
)

UTC_PLUS_EIGHT = timezone(timedelta(hours=8))


def pit_values() -> dict[str, Any]:
    return {
        "event_time": datetime(2026, 8, 31, 7, 0, tzinfo=UTC),
        "available_at": datetime(2026, 9, 1, 0, 15, tzinfo=UTC),
        "observed_at": datetime(2026, 9, 1, 0, 20, tzinfo=UTC),
        "ingested_at": datetime(2026, 9, 1, 0, 21, tzinfo=UTC),
        "source_updated_at": datetime(2026, 9, 1, 0, 10, tzinfo=UTC),
        "provider": "example",
        "ingestion_run_id": "run-base",
    }


def provider_result_contract(**updates: Any) -> ProviderResult:
    request_id = "request-001"
    request = DataRequest(dataset=DatasetName.DAILY_BAR, request_id=request_id)
    values: dict[str, Any] = {
        "provider": "example",
        "dataset": DatasetName.DAILY_BAR,
        "request": request,
        "request_fingerprint": request_fingerprint(request),
        "observed_at": datetime(2026, 9, 1, 8, 30, tzinfo=UTC),
        "source_columns": ("fixture",),
        "source_header_evidence": SourceHeaderEvidence.OBSERVED,
        "rows": (),
        "request_id": request_id,
        "source_schema_version": "fixture.source.v1",
    }
    values.update(updates)
    return ProviderResult(**values)


def test_record_after_decision_time_is_not_eligible() -> None:
    decision_time = datetime(2026, 9, 1, 0, 30, tzinfo=UTC)
    metadata = PITMetadata(
        event_time=datetime(2026, 8, 31, 7, 0, tzinfo=UTC),
        available_at=decision_time + timedelta(minutes=15),
        observed_at=decision_time + timedelta(minutes=20),
        ingested_at=decision_time + timedelta(minutes=21),
        provider="example",
        ingestion_run_id="run-001",
    )

    assert metadata.is_available_by(decision_time) is False


def test_unknown_availability_is_fail_closed() -> None:
    decision_time = datetime(2026, 9, 1, 0, 30, tzinfo=UTC)
    metadata = PITMetadata(
        event_time=decision_time - timedelta(days=1),
        available_at=None,
        observed_at=decision_time - timedelta(hours=1),
        ingested_at=decision_time - timedelta(minutes=59),
        provider="example",
        ingestion_run_id="run-002",
    )

    assert metadata.is_available_by(decision_time) is False


def test_invalid_observation_ingestion_order_is_rejected() -> None:
    now = datetime(2026, 9, 1, 1, 0, tzinfo=UTC)
    with pytest.raises(pydantic.ValidationError):
        PITMetadata(
            event_time=now - timedelta(days=1),
            available_at=now - timedelta(hours=1),
            observed_at=now,
            ingested_at=now - timedelta(minutes=1),
            provider="example",
            ingestion_run_id="run-003",
        )


@pytest.mark.parametrize(
    "field_name",
    [
        "event_time",
        "available_at",
        "observed_at",
        "ingested_at",
        "source_updated_at",
    ],
)
def test_pit_timestamps_must_be_timezone_aware(field_name: str) -> None:
    values = pit_values()
    values[field_name] = datetime(2026, 9, 1, 0, 15)

    with pytest.raises(pydantic.ValidationError, match=rf"{field_name} must be timezone-aware"):
        PITMetadata(**values)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("event_time", "2026-08-31T07:00:00Z"),
        ("event_time", date(2026, 8, 31)),
        ("available_at", 1_788_259_260),
        ("observed_at", "2026-09-01T00:20:00Z"),
        ("ingested_at", 1_788_259_260_000),
        ("source_updated_at", "2026-09-01T00:10:00Z"),
    ],
)
def test_pit_timestamps_reject_python_string_and_epoch_coercion(
    field_name: str,
    value: object,
) -> None:
    values = pit_values()
    values[field_name] = value

    with pytest.raises(pydantic.ValidationError):
        PITMetadata(**values)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("provider", "Tushare"),
        ("provider", "bad-provider"),
        ("provider", " provider"),
        ("provider", 1),
        ("ingestion_run_id", "run/unsafe"),
        ("ingestion_run_id", " run-unsafe"),
        ("ingestion_run_id", "x" * 129),
        ("ingestion_run_id", 1),
    ],
)
def test_pit_lineage_identifiers_are_canonical_and_path_safe(
    field_name: str,
    value: object,
) -> None:
    values = pit_values()
    values[field_name] = value

    with pytest.raises(pydantic.ValidationError):
        PITMetadata(**values)


def test_pit_timestamps_are_normalized_to_utc_before_comparison() -> None:
    decision_time = datetime(2026, 9, 1, 8, 30, tzinfo=UTC_PLUS_EIGHT)
    metadata = PITMetadata(
        event_time=datetime(2026, 8, 31, 15, 0, tzinfo=UTC_PLUS_EIGHT),
        available_at=datetime(2026, 9, 1, 8, 30, tzinfo=UTC_PLUS_EIGHT),
        observed_at=datetime(2026, 9, 1, 8, 31, tzinfo=UTC_PLUS_EIGHT),
        ingested_at=datetime(2026, 9, 1, 8, 32, tzinfo=UTC_PLUS_EIGHT),
        provider="example",
        ingestion_run_id="run-004",
    )

    assert metadata.event_time == datetime(2026, 8, 31, 7, 0, tzinfo=UTC)
    assert metadata.available_at == datetime(2026, 9, 1, 0, 30, tzinfo=UTC)
    assert metadata.observed_at.tzinfo is UTC
    assert metadata.ingested_at.tzinfo is UTC
    assert metadata.is_available_by(decision_time) is True


def test_naive_decision_time_is_rejected() -> None:
    metadata = PITMetadata(**pit_values())

    with pytest.raises(ValueError, match="decision_time must be timezone-aware"):
        metadata.is_available_by(datetime(2026, 9, 1, 8, 30))


def test_data_request_normalizes_aware_as_of_to_utc() -> None:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        as_of=datetime(2026, 9, 1, 8, 30, tzinfo=UTC_PLUS_EIGHT),
    )

    assert request.as_of == datetime(2026, 9, 1, 0, 30, tzinfo=UTC)
    assert request.as_of is not None and request.as_of.tzinfo is UTC


def test_data_request_rejects_naive_as_of() -> None:
    with pytest.raises(pydantic.ValidationError, match="as_of must be timezone-aware"):
        DataRequest(dataset=DatasetName.DAILY_BAR, as_of=datetime(2026, 9, 1, 8, 30))


def test_data_request_rejects_reversed_date_range() -> None:
    with pytest.raises(
        pydantic.ValidationError,
        match="start_date cannot be later than end_date",
    ):
        DataRequest(
            dataset=DatasetName.DAILY_BAR,
            start_date=date(2026, 9, 2),
            end_date=date(2026, 9, 1),
        )


@pytest.mark.parametrize(
    "updates",
    [
        {"dataset": "daily_bar"},
        {"start_date": "2026-09-01"},
        {"start_date": datetime(2026, 9, 1)},
        {"start_date": 0},
        {"symbols": ["600000.SH"]},
        {"as_of": "2026-09-01T08:30:00Z"},
        {"as_of": date(2026, 9, 1)},
    ],
)
def test_data_request_rejects_python_type_coercion(updates: dict[str, object]) -> None:
    values: dict[str, object] = {"dataset": DatasetName.DAILY_BAR}
    values.update(updates)

    with pytest.raises(pydantic.ValidationError):
        DataRequest(**values)


def test_request_fingerprint_is_stable_across_run_ids_and_mapping_order() -> None:
    request_a = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id="run-a",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 2),
        symbols=("600000.SH", "000001.SZ"),
        as_of=datetime(2026, 9, 2, 8, 0, tzinfo=UTC),
        options={"adjustment": "none", "page": 1},
    )
    request_b = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id="run-b",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 2),
        symbols=("000001.SZ", "600000.SH"),
        as_of=datetime(2026, 9, 2, 16, 0, tzinfo=UTC_PLUS_EIGHT),
        options={"page": 1, "adjustment": "none"},
    )

    assert canonical_request_bytes(request_a) == canonical_request_bytes(request_b)
    assert request_fingerprint(request_a) == request_fingerprint(request_b)
    assert len(request_fingerprint(request_a)) == 64
    assert json.loads(canonical_request_bytes(request_a))["format_version"] == (
        REQUEST_FINGERPRINT_FORMAT
    )


@pytest.mark.parametrize(
    "changed_request",
    [
        DataRequest(
            dataset=DatasetName.DAILY_INDICATOR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            symbols=("600000.SH",),
            options={"adjustment": "none"},
        ),
        DataRequest(
            dataset=DatasetName.DAILY_BAR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
            symbols=("600000.SH",),
            options={"adjustment": "none"},
        ),
        DataRequest(
            dataset=DatasetName.DAILY_BAR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            symbols=("000001.SZ",),
            options={"adjustment": "none"},
        ),
        DataRequest(
            dataset=DatasetName.DAILY_BAR,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
            symbols=("600000.SH",),
            options={"adjustment": "qfq"},
        ),
    ],
)
def test_request_fingerprint_changes_with_material_scope(
    changed_request: DataRequest,
) -> None:
    baseline = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 2),
        symbols=("600000.SH",),
        options={"adjustment": "none"},
    )

    assert request_fingerprint(changed_request) != request_fingerprint(baseline)


def test_data_request_options_are_deeply_immutable_and_serializable() -> None:
    source = {"filters": {"boards": ["main", "chinext"]}}
    request = DataRequest(dataset=DatasetName.DAILY_BAR, options=source)
    source["filters"]["boards"].append("bse")

    with pytest.raises(TypeError):
        request.options["new"] = True  # type: ignore[index]

    filters = request.options["filters"]
    assert isinstance(filters, Mapping)
    with pytest.raises(TypeError):
        filters["boards"] = ()  # type: ignore[index]

    assert request.options["filters"]["boards"] == ("main", "chinext")
    assert request.model_dump(mode="json")["options"] == {
        "filters": {"boards": ["main", "chinext"]}
    }

    empty_request = DataRequest(dataset=DatasetName.DAILY_BAR)
    with pytest.raises(TypeError):
        empty_request.options["new"] = True  # type: ignore[index]
    assert request.model_copy(deep=True).options == request.options


@pytest.mark.parametrize("invalid", [math.inf, math.nan, {"not-json"}])
def test_data_request_options_reject_non_json_values(invalid: Any) -> None:
    with pytest.raises(pydantic.ValidationError, match=r"JSON-compatible|NaN|Infinity"):
        DataRequest(dataset=DatasetName.DAILY_BAR, options={"invalid": invalid})


@pytest.mark.parametrize(
    ("start_date", "end_date"),
    [
        (date(2026, 9, 1), date(2026, 9, 1)),
        (date(2026, 9, 1), None),
        (None, date(2026, 9, 1)),
        (None, None),
    ],
)
def test_data_request_accepts_ordered_or_open_date_range(
    start_date: date | None,
    end_date: date | None,
) -> None:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        start_date=start_date,
        end_date=end_date,
    )

    assert request.start_date == start_date
    assert request.end_date == end_date


@pytest.mark.parametrize(
    "factory",
    [
        lambda naive: ProviderHealth(
            provider="example",
            healthy=True,
            checked_at=naive,
        ),
        lambda naive: provider_result_contract(observed_at=naive),
    ],
)
def test_provider_contract_timestamps_must_be_timezone_aware(factory: Any) -> None:
    with pytest.raises(pydantic.ValidationError, match="must be timezone-aware"):
        factory(datetime(2026, 9, 1, 8, 30))


def test_provider_result_rows_are_deeply_immutable_and_serializable() -> None:
    source_rows = [{"symbol": "600000.SH", "evidence": {"tags": ["quality"]}}]
    result = provider_result_contract(
        source_columns=("symbol", "evidence"),
        rows=tuple(source_rows),
    )
    source_rows[0]["symbol"] = "changed"

    with pytest.raises(TypeError):
        result.rows[0]["symbol"] = "changed-again"  # type: ignore[index]

    evidence = result.rows[0]["evidence"]
    assert isinstance(evidence, Mapping)
    assert evidence["tags"] == ("quality",)
    assert result.model_dump(mode="json")["rows"] == [
        {"symbol": "600000.SH", "evidence": {"tags": ["quality"]}}
    ]


def test_provider_result_rejects_header_row_mismatch() -> None:
    with pytest.raises(pydantic.ValidationError, match="does not match source_columns"):
        provider_result_contract(
            source_columns=("expected",),
            rows=({"unexpected": "value"},),
        )


def test_provider_result_rejects_declared_empty_header_with_rows() -> None:
    with pytest.raises(pydantic.ValidationError, match="declared-empty"):
        provider_result_contract(
            source_columns=("fixture",),
            source_header_evidence=SourceHeaderEvidence.DECLARED_EMPTY_PROJECTION,
            rows=({"fixture": "value"},),
        )


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        (
            {
                "request": DataRequest(
                    dataset=DatasetName.DAILY_INDICATOR,
                    request_id="request-001",
                )
            },
            "dataset must match request.dataset",
        ),
        (
            {
                "request": DataRequest(
                    dataset=DatasetName.DAILY_BAR,
                    request_id="other-request",
                )
            },
            "request_id must match request.request_id",
        ),
        ({"request_fingerprint": "0" * 64}, "request_fingerprint does not match"),
    ],
)
def test_provider_result_rejects_mismatched_request_lineage(
    updates: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(pydantic.ValidationError, match=message):
        provider_result_contract(**updates)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: ProviderHealth(
            provider="example",
            healthy=1,
            checked_at=datetime(2026, 9, 1, 8, 30, tzinfo=UTC),
        ),
        lambda: ProviderHealth(
            provider="example",
            healthy=True,
            checked_at="2026-09-01T08:30:00Z",
        ),
        lambda: ProviderHealth(
            provider="example",
            healthy=True,
            checked_at=1_788_259_260,
        ),
        lambda: provider_result_contract(dataset="daily_bar"),
        lambda: provider_result_contract(rows=[]),
        lambda: provider_result_contract(observed_at=date(2026, 9, 1)),
    ],
)
def test_provider_contracts_reject_python_type_coercion(factory: Any) -> None:
    with pytest.raises(pydantic.ValidationError):
        factory()


@pytest.mark.parametrize(
    "factory",
    [
        lambda: ProviderHealth(
            provider="Bad-Provider",
            healthy=True,
            checked_at=datetime(2026, 9, 1, 8, 30, tzinfo=UTC),
        ),
        lambda: provider_result_contract(request_id="unsafe/request"),
    ],
)
def test_provider_contract_lineage_identifiers_are_path_safe(factory: Any) -> None:
    with pytest.raises(pydantic.ValidationError):
        factory()


@pytest.mark.parametrize(
    "factory",
    [
        lambda: DataRequest(dataset=DatasetName.DAILY_BAR, symbol=("600000.SH",)),
        lambda: PITMetadata(**pit_values(), source_id="typo"),
        lambda: ProviderHealth(
            provider="example",
            healthy=True,
            checked_at=datetime(2026, 9, 1, 8, 30, tzinfo=UTC),
            detail="typo",
        ),
        lambda: provider_result_contract(warning=("typo",)),
    ],
)
def test_provider_contracts_reject_unknown_fields(factory: Any) -> None:
    with pytest.raises(pydantic.ValidationError, match="extra_forbidden"):
        factory()
