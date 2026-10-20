from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

import ashare_decision_engine.storage.market_bronze_lineage as lineage_module
from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.storage.bronze import PublishedBronzeResult, publish_bronze_result
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market_bronze_lineage import (
    MarketBronzeLineageError,
    MarketBronzeLineageIntegrityError,
    verify_market_bronze_lineage,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef, SourceRunLineage

OBSERVED_AT = datetime(2026, 9, 1, 8, 2, tzinfo=UTC)
OWNER_CREATED_AT = OBSERVED_AT + timedelta(minutes=1)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _result(
    *,
    run_id: str,
    provider: str = "fixture",
    dataset: DatasetName = DatasetName.DAILY_BAR,
    observed_at: datetime = OBSERVED_AT,
) -> ProviderResult:
    request = DataRequest(
        dataset=dataset,
        request_id=run_id,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 1),
        symbols=("600000.SH",),
        options={"adjust": "none"},
    )
    columns = ("ts_code", "trade_date", "close")
    return ProviderResult(
        provider=provider,
        dataset=dataset,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=observed_at,
        source_columns=columns,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=({"ts_code": "600000.SH", "trade_date": "20260901", "close": "10.50"},),
        request_id=run_id,
        source_schema_version=f"{provider}.{dataset.value}.source.v1",
    )


def _publish(
    layout: LakeLayout,
    *,
    run_id: str,
    provider: str = "fixture",
    dataset: DatasetName = DatasetName.DAILY_BAR,
    observed_at: datetime = OBSERVED_AT,
) -> PublishedBronzeResult:
    return publish_bronze_result(
        layout=layout,
        result=_result(
            run_id=run_id,
            provider=provider,
            dataset=dataset,
            observed_at=observed_at,
        ),
    )


def test_single_source_is_verified_and_available_by_exact_reference(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-single")

    verified = verify_market_bronze_lineage(
        layout.root,
        dataset=DatasetName.DAILY_BAR,
        owner_created_at=OWNER_CREATED_AT,
        source_runs=(published.source_lineage,),
    )

    assert verified.results == (verified.get_by_reference(published.reference),)
    assert verified.by_reference[published.reference].result == published.result
    with pytest.raises(KeyError, match="was not verified"):
        verified.get_by_reference(
            ManifestRef(
                path="bronze/provider=fixture/dataset=daily_bar/run_id=absent/manifest.json",
                sha256="a" * 64,
            )
        )


def test_multiple_sources_are_unique_and_sorted_by_exact_reference(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    later_path = _publish(layout, run_id="run-z", provider="fixture_z")
    earlier_path = _publish(layout, run_id="run-a", provider="fixture_a")

    verified = verify_market_bronze_lineage(
        layout.root,
        dataset=DatasetName.DAILY_BAR,
        owner_created_at=OWNER_CREATED_AT,
        source_runs=(
            later_path.source_lineage,
            later_path.source_lineage,
            earlier_path.source_lineage,
        ),
    )

    assert tuple(result.reference for result in verified.results) == (
        earlier_path.reference,
        later_path.reference,
    )
    assert tuple(verified.by_reference) == (
        earlier_path.reference,
        later_path.reference,
    )


def test_duplicate_reference_is_loaded_once_but_every_owner_is_validated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-duplicate")
    calls: list[ManifestRef] = []
    original = lineage_module.load_bronze_result

    def counted_load(data_root: Path, reference: ManifestRef):  # type: ignore[no-untyped-def]
        calls.append(reference)
        return original(data_root, reference)

    monkeypatch.setattr(lineage_module, "load_bronze_result", counted_load)
    spliced_owner = published.source_lineage.model_copy(update={"request_fingerprint": "b" * 64})

    with pytest.raises(MarketBronzeLineageIntegrityError, match="lineage"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=OWNER_CREATED_AT,
            source_runs=(published.source_lineage, spliced_owner),
        )

    assert calls == [published.reference]


@pytest.mark.parametrize(
    "update",
    [
        {"provider": "spliced_provider"},
        {"run_id": "spliced-run"},
        {"request_fingerprint": "b" * 64},
        {"source_schema_fingerprint": "c" * 64},
    ],
    ids=("provider", "run", "request", "source-schema"),
)
def test_provider_run_request_and_schema_splices_are_rejected(
    tmp_path: Path,
    update: dict[str, str],
) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-owner")
    spliced_owner = published.source_lineage.model_copy(update=update)

    with pytest.raises(MarketBronzeLineageIntegrityError, match="lineage"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=OWNER_CREATED_AT,
            source_runs=(spliced_owner,),
        )


def test_dataset_splice_is_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-dataset")

    with pytest.raises(MarketBronzeLineageIntegrityError, match="dataset"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_INDICATOR,
            owner_created_at=OWNER_CREATED_AT,
            source_runs=(published.source_lineage,),
        )


def test_future_bronze_observation_is_rejected(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-future")

    with pytest.raises(MarketBronzeLineageIntegrityError, match="observed_at"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=OBSERVED_AT - timedelta(microseconds=1),
            source_runs=(published.source_lineage,),
        )


def test_payload_tamper_is_wrapped_as_lineage_integrity_error(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-tamper")
    published.payload_path.write_bytes(published.payload_path.read_bytes() + b"tamper")

    with pytest.raises(MarketBronzeLineageIntegrityError, match="exact verification"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=OWNER_CREATED_AT,
            source_runs=(published.source_lineage,),
        )


def test_missing_manifest_is_wrapped_as_lineage_integrity_error(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    published = _publish(layout, run_id="run-missing")
    published.manifest_path.unlink()

    with pytest.raises(MarketBronzeLineageIntegrityError, match="does not exist"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=OWNER_CREATED_AT,
            source_runs=(published.source_lineage,),
        )


def test_invalid_owner_time_and_empty_lineage_fail_before_loading(tmp_path: Path) -> None:
    layout = _layout(tmp_path)

    with pytest.raises(MarketBronzeLineageError, match="timezone-aware"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=datetime(2026, 9, 1, 8, 3),
            source_runs=(
                SourceRunLineage(
                    run_id="never-loaded",
                    provider="fixture",
                    request_fingerprint="a" * 64,
                    source_schema_fingerprint="b" * 64,
                    source_manifest=ManifestRef(
                        path=(
                            "bronze/provider=fixture/dataset=daily_bar/"
                            "run_id=never-loaded/manifest.json"
                        ),
                        sha256="c" * 64,
                    ),
                ),
            ),
        )

    with pytest.raises(MarketBronzeLineageError, match="at least one"):
        verify_market_bronze_lineage(
            layout.root,
            dataset=DatasetName.DAILY_BAR,
            owner_created_at=OWNER_CREATED_AT,
            source_runs=(),
        )
