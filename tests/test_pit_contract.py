from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from ashare_decision_engine.data import PITMetadata


UTC = timezone.utc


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
    with pytest.raises(ValidationError):
        PITMetadata(
            event_time=now - timedelta(days=1),
            available_at=now - timedelta(hours=1),
            observed_at=now,
            ingested_at=now - timedelta(minutes=1),
            provider="example",
            ingestion_run_id="run-003",
        )
