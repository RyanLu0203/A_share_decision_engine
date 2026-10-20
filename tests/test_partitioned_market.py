from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.market_data import (
    AdjustmentFactorRecord,
    DailyBarRecord,
    DailyIndicatorRecord,
    IntradaySuspensionWindow,
    SuspensionRecord,
    SuspensionState,
)
from ashare_decision_engine.data.quality import QualityStatus
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage import partitioned_market as storage
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import ManifestQualitySummary
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_BAR_SPEC,
    DAILY_INDICATOR_SPEC,
    SUSPENSION_SPEC,
    MarketDatasetSpec,
    canonical_market_table_content_hash,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    ManifestRef,
    ParquetFileRef,
    PartitionKey,
    PartitionManifest,
    PartitionRef,
    QualityEvidence,
    canonical_json_bytes,
)
from ashare_decision_engine.storage.partitioned_market import (
    MARKET_PARTITION_WRITER_VERSION,
    MarketPartitionConflictError,
    MarketPartitionIntegrityError,
    MarketPartitionStorageError,
    MarketPartitionWriteContext,
    PublishedMarketPartition,
    load_market_partition,
    publish_market_partition,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
PARTITION = PartitionKey(year=2026, month=9)
TRADE_DATE = date(2026, 9, 1)


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data" / "state" / "state.sqlite3",
    )


def _pit(
    trade_date: date,
    event_time: time,
    *,
    provider: str = "fixture",
    run_id: str = "run-001",
    symbol: str = "600000.SH",
) -> PITMetadata:
    event = datetime.combine(trade_date, event_time, tzinfo=SHANGHAI)
    observed = event.astimezone(UTC) + timedelta(minutes=2)
    return PITMetadata(
        event_time=event,
        available_at=observed - timedelta(minutes=1),
        observed_at=observed,
        ingested_at=observed + timedelta(minutes=1),
        provider=provider,
        source_record_id=f"{symbol}/{trade_date.isoformat()}",
        source_updated_at=observed,
        revision_id="revision-1",
        ingestion_run_id=run_id,
    )


def _bars() -> tuple[DailyBarRecord, ...]:
    return (
        DailyBarRecord(
            symbol="600000.SH",
            exchange=Exchange.SSE,
            trade_date=TRADE_DATE,
            open=Decimal("10.00"),
            high=Decimal("10.80"),
            low=Decimal("9.90"),
            close=Decimal("10.50"),
            pre_close=Decimal("9.95"),
            volume_shares=100_000,
            amount_cny=Decimal("1040000.00"),
            pit=_pit(TRADE_DATE, time(15)),
        ),
        DailyBarRecord(
            symbol="000001.SZ",
            exchange=Exchange.SZSE,
            trade_date=date(2026, 9, 2),
            open=Decimal("12.00"),
            high=Decimal("12.50"),
            low=Decimal("11.80"),
            close=Decimal("12.30"),
            pre_close=Decimal("11.90"),
            volume_shares=200_000,
            amount_cny=Decimal("2440000.00"),
            pit=_pit(
                date(2026, 9, 2),
                time(15),
                symbol="000001.SZ",
            ),
        ),
    )


def _indicator() -> DailyIndicatorRecord:
    return DailyIndicatorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        turnover_rate_pct=Decimal("1.2"),
        free_float_turnover_rate_pct=Decimal("1.5"),
        volume_ratio=Decimal("0.9"),
        total_market_cap_cny=Decimal("100000000000"),
        circulating_market_cap_cny=Decimal("80000000000"),
        total_shares=10_000_000_000,
        circulating_shares=8_000_000_000,
        free_float_shares=6_000_000_000,
        pe_ttm=Decimal("12.3"),
        pb=Decimal("1.2"),
        ps_ttm=Decimal("2.3"),
        dividend_yield_ttm_pct=Decimal("3.4"),
        pit=_pit(TRADE_DATE, time(15)),
    )


def _factor() -> AdjustmentFactorRecord:
    return AdjustmentFactorRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        adjustment_factor=Decimal("1.234567"),
        pit=_pit(TRADE_DATE, time()),
    )


def _suspension() -> SuspensionRecord:
    window = IntradaySuspensionWindow(start_time=time(9, 30), end_time=time(10, 30))
    return SuspensionRecord(
        symbol="600000.SH",
        exchange=Exchange.SSE,
        trade_date=TRADE_DATE,
        state=SuspensionState.INTRADAY_SUSPENSION,
        intraday_window=window,
        suspension_reason="material announcement",
        pit=_pit(TRADE_DATE, window.start_time),
    )


def _quality(spec: MarketDatasetSpec, row_count: int) -> QualityEvidence:
    report_sha = "a" * 64
    return QualityEvidence(
        summary=ManifestQualitySummary(
            status=QualityStatus.GREEN,
            warning_count=0,
            error_count=0,
            issue_codes=(),
        ),
        report=ManifestRef(
            path=(
                f"_metadata/dataset={spec.dataset.value}/quality/"
                f"report_sha256={report_sha}/report.json"
            ),
            sha256=report_sha,
        ),
        expected_rows=row_count,
        observed_rows=row_count,
        accepted_rows=row_count,
        rejected_rows=0,
    )


def _context(spec: MarketDatasetSpec, row_count: int) -> MarketPartitionWriteContext:
    return MarketPartitionWriteContext(
        normalizer_version=f"{spec.table}.normalizer.v1",
        parent_partition_version=None,
        created_at=datetime(2026, 9, 2, 8, tzinfo=UTC),
        applied_batches=(
            ManifestRef(
                path=(
                    f"_metadata/dataset={spec.dataset.value}/batches/run_id=run-001/manifest.json"
                ),
                sha256="b" * 64,
            ),
        ),
        quality=_quality(spec, row_count),
        code_commit="commit-abc",
        config_hash="config-abc",
    )


def _publish_bars(tmp_path: Path) -> PublishedMarketPartition:
    records = _bars()
    return publish_market_partition(
        layout=_layout(tmp_path),
        spec=DAILY_BAR_SPEC,
        partition=PARTITION,
        table=market_records_to_arrow_table(reversed(records), spec=DAILY_BAR_SPEC),
        context=_context(DAILY_BAR_SPEC, len(records)),
    )


@pytest.mark.parametrize(
    ("spec", "records"),
    [
        (DAILY_BAR_SPEC, _bars()),
        (DAILY_INDICATOR_SPEC, (_indicator(),)),
        (ADJUSTMENT_FACTOR_SPEC, (_factor(),)),
        (SUSPENSION_SPEC, (_suspension(),)),
    ],
)
def test_publish_and_exact_ref_round_trip_all_registered_market_specs(
    tmp_path: Path,
    spec: MarketDatasetSpec,
    records: tuple[Any, ...],
) -> None:
    layout = _layout(tmp_path)
    table = market_records_to_arrow_table(records, spec=spec)

    published = publish_market_partition(
        layout=layout,
        spec=spec,
        partition=PARTITION,
        table=table,
        context=_context(spec, table.num_rows),
    )
    loaded = load_market_partition(layout.silver, published.reference, spec=spec)

    assert published.created
    assert loaded.table.combine_chunks().equals(table.combine_chunks(), check_metadata=True)
    assert loaded.manifest.partition_content_hash == canonical_market_table_content_hash(
        table,
        spec=spec,
    )
    assert loaded.manifest.quality.accepted_rows == table.num_rows
    assert loaded.manifest.writer_version == MARKET_PARTITION_WRITER_VERSION
    assert loaded.manifest.writer_version != spec.writer_version
    assert published.version_directory == (
        layout.silver
        / f"dataset={spec.dataset.value}"
        / "year=2026"
        / "month=09"
        / f"partition_version={published.reference.partition_version}"
    )
    assert published.reference.manifest.path.endswith(
        f"partition_version={published.reference.partition_version}/partition-manifest.json"
    )
    parquet = pq.ParquetFile(published.parquet_paths[0])
    assert parquet.metadata is not None
    assert parquet.metadata.format_version == "2.6"
    assert {
        parquet.metadata.row_group(group_index).column(column_index).compression
        for group_index in range(parquet.metadata.num_row_groups)
        for column_index in range(parquet.metadata.row_group(group_index).num_columns)
    } == {"ZSTD"}
    assert not tuple(layout.staging.iterdir())


def test_same_manifest_is_an_exact_idempotent_no_op(tmp_path: Path) -> None:
    first = _publish_bars(tmp_path)
    second = _publish_bars(tmp_path)

    assert first.created
    assert not second.created
    assert second.reference == first.reference
    assert second.manifest == first.manifest
    assert second.parquet_paths == first.parquet_paths
    assert not tuple(_layout(tmp_path).staging.iterdir())


def test_rejects_empty_out_of_month_and_unregistered_spec_before_publication(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    empty = market_records_to_arrow_table((), spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketPartitionStorageError, match="empty"):
        publish_market_partition(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            partition=PARTITION,
            table=empty,
            context=_context(DAILY_BAR_SPEC, 0),
        )

    october_record = _bars()[0].model_copy(
        update={
            "trade_date": date(2026, 10, 1),
            "pit": _pit(date(2026, 10, 1), time(15)),
        }
    )
    october = market_records_to_arrow_table((october_record,), spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketPartitionStorageError, match="declared monthly"):
        publish_market_partition(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            partition=PARTITION,
            table=october,
            context=_context(DAILY_BAR_SPEC, 1),
        )

    impostor = replace(DAILY_BAR_SPEC)
    with pytest.raises(MarketPartitionStorageError, match="registered"):
        publish_market_partition(
            layout=layout,
            spec=impostor,
            partition=PARTITION,
            table=market_records_to_arrow_table(_bars(), spec=DAILY_BAR_SPEC),
            context=_context(DAILY_BAR_SPEC, 2),
        )
    assert not layout.root.exists()


def test_quality_accepted_rows_is_checked_before_staging(tmp_path: Path) -> None:
    table = market_records_to_arrow_table(_bars(), spec=DAILY_BAR_SPEC)
    with pytest.raises(MarketPartitionStorageError, match="accepted_rows"):
        publish_market_partition(
            layout=_layout(tmp_path),
            spec=DAILY_BAR_SPEC,
            partition=PARTITION,
            table=table,
            context=_context(DAILY_BAR_SPEC, 1),
        )
    assert not _layout(tmp_path).root.exists()


def test_exact_parquet_size_sha_and_manifest_hash_are_enforced(tmp_path: Path) -> None:
    published = _publish_bars(tmp_path)
    parquet_path = published.parquet_paths[0]
    parquet_path.write_bytes(parquet_path.read_bytes() + b"tampered")

    with pytest.raises(MarketPartitionIntegrityError, match="size"):
        load_market_partition(
            _layout(tmp_path).silver,
            published.reference,
            spec=DAILY_BAR_SPEC,
        )

    published = _publish_bars(tmp_path / "manifest")
    published.manifest_path.write_bytes(published.manifest_path.read_bytes() + b" ")
    with pytest.raises(MarketPartitionIntegrityError, match="checksum"):
        load_market_partition(
            _layout(tmp_path / "manifest").silver,
            published.reference,
            spec=DAILY_BAR_SPEC,
        )

    published = _publish_bars(tmp_path / "reference")
    bad_reference = PartitionRef(
        partition=published.reference.partition,
        partition_version="0" * 64,
        partition_content_hash=published.reference.partition_content_hash,
        manifest=ManifestRef(
            path=published.reference.manifest.path,
            sha256="0" * 64,
        ),
        row_count=published.reference.row_count,
        min_date=published.reference.min_date,
        max_date=published.reference.max_date,
    )
    with pytest.raises(MarketPartitionIntegrityError, match="not canonical"):
        load_market_partition(
            _layout(tmp_path / "reference").silver,
            bad_reference,
            spec=DAILY_BAR_SPEC,
        )


@pytest.mark.parametrize("tamper", ["size", "sha", "content"])
def test_manifest_pinned_size_hash_and_logical_content_are_recomputed(
    tmp_path: Path,
    tamper: str,
) -> None:
    published = _publish_bars(tmp_path)
    original_file = published.manifest.files[0]
    updates: dict[str, object]
    if tamper == "size":
        updates = {"size_bytes": original_file.size_bytes + 1}
    elif tamper == "sha":
        updates = {"sha256": "0" * 64}
    else:
        updates = {"partition_content_hash": "0" * 64}
    rewritten = _rewrite_partition_manifest(published, updates)

    expected = {
        "size": "size",
        "sha": "SHA-256",
        "content": "logical content hash",
    }[tamper]
    with pytest.raises(MarketPartitionIntegrityError, match=expected):
        load_market_partition(
            _layout(tmp_path).silver,
            rewritten,
            spec=DAILY_BAR_SPEC,
        )


@pytest.mark.parametrize("tamper", ["schema", "order", "duplicate", "date", "content"])
def test_reader_rejects_tampered_schema_order_duplicate_date_and_row_content(
    tmp_path: Path,
    tamper: str,
) -> None:
    published = _publish_bars(tmp_path)
    # ``read_table(path)`` performs Hive partition discovery for our canonical
    # ``key=value`` path. The replay reader intentionally reads the pinned file
    # object directly, so mutation fixtures do the same.
    table = pq.ParquetFile(published.parquet_paths[0]).read()
    if tamper == "schema":
        tampered_table = table.replace_schema_metadata({b"tampered": b"true"})
    elif tamper == "order":
        tampered_table = table.take(pa.array([1, 0]))
    elif tamper == "duplicate":
        tampered_table = table.take(pa.array([0, 0]))
    elif tamper == "date":
        rows = table.to_pylist()
        for index, row in enumerate(rows, start=1):
            new_date = date(2026, 10, index)
            delta = new_date - row["trade_date"]
            row["trade_date"] = new_date
            pit = row["pit"]
            assert isinstance(pit, dict)
            for name in (
                "event_time",
                "available_at",
                "observed_at",
                "ingested_at",
                "source_updated_at",
            ):
                if pit[name] is not None:
                    pit[name] += delta
        tampered_table = pa.Table.from_pylist(rows, schema=DAILY_BAR_SPEC.arrow_schema)
    else:
        rows = table.to_pylist()
        rows[0]["amount_cny"] = Decimal("1030000.000000")
        tampered_table = pa.Table.from_pylist(rows, schema=DAILY_BAR_SPEC.arrow_schema)
    rewritten = _rewrite_partition_parquet(published, tampered_table)

    expected = {
        "schema": "Arrow/canonical contract",
        "order": "canonical order",
        "duplicate": "duplicate",
        "date": "outside",
        "content": "logical content hash",
    }[tamper]
    with pytest.raises(MarketPartitionIntegrityError, match=expected):
        load_market_partition(
            _layout(tmp_path).silver,
            rewritten,
            spec=DAILY_BAR_SPEC,
        )


def test_reference_identity_and_manifest_schema_are_cross_checked(tmp_path: Path) -> None:
    published = _publish_bars(tmp_path)
    bad_content_ref = PartitionRef(
        partition=published.reference.partition,
        partition_version=published.reference.partition_version,
        partition_content_hash="0" * 64,
        manifest=published.reference.manifest,
        row_count=published.reference.row_count,
        min_date=published.reference.min_date,
        max_date=published.reference.max_date,
    )
    with pytest.raises(MarketPartitionIntegrityError, match="reference disagrees"):
        load_market_partition(
            _layout(tmp_path).silver,
            bad_content_ref,
            spec=DAILY_BAR_SPEC,
        )

    published = _publish_bars(tmp_path / "schema")
    rewritten = _rewrite_partition_manifest(
        published,
        {"canonical_schema_fingerprint": "0" * 64},
    )
    with pytest.raises(MarketPartitionIntegrityError, match="identity/writer/schema/key"):
        load_market_partition(
            _layout(tmp_path / "schema").silver,
            rewritten,
            spec=DAILY_BAR_SPEC,
        )


def test_symlinked_parquet_and_damaged_existing_target_are_conflicts(tmp_path: Path) -> None:
    published = _publish_bars(tmp_path)
    outside = tmp_path / "outside.parquet"
    outside.write_bytes(published.parquet_paths[0].read_bytes())
    published.parquet_paths[0].unlink()
    published.parquet_paths[0].symlink_to(outside)

    with pytest.raises(MarketPartitionIntegrityError, match="symbolic link"):
        load_market_partition(
            _layout(tmp_path).silver,
            published.reference,
            spec=DAILY_BAR_SPEC,
        )
    with pytest.raises(MarketPartitionConflictError, match="failed verification"):
        _publish_bars(tmp_path)
    assert outside.is_file()


def test_extra_file_makes_existing_immutable_target_a_conflict(tmp_path: Path) -> None:
    published = _publish_bars(tmp_path)
    (published.version_directory / "unexpected.bin").write_bytes(b"unexpected")

    with pytest.raises(MarketPartitionConflictError, match="failed verification"):
        _publish_bars(tmp_path)


def test_preexisting_arbitrary_target_is_never_replaced(tmp_path: Path) -> None:
    published = _publish_bars(tmp_path)
    preserved = published.version_directory.parent / "preserved-original"
    published.version_directory.rename(preserved)
    published.version_directory.mkdir()
    marker = published.version_directory / "owner-marker.txt"
    marker.write_text("must survive", encoding="utf-8")

    with pytest.raises(MarketPartitionConflictError, match="failed verification"):
        _publish_bars(tmp_path)

    assert marker.read_text(encoding="utf-8") == "must survive"
    assert preserved.is_dir()
    assert not tuple(_layout(tmp_path).staging.iterdir())


def test_target_created_after_precheck_is_not_replaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_rename = storage._rename_directory_no_replace
    raced_target: list[Path] = []
    original_inode: list[int] = []

    def create_empty_target_then_rename(source: Path, target: Path) -> None:
        target.mkdir()
        raced_target.append(target)
        original_inode.append(target.stat().st_ino)
        real_rename(source, target)

    monkeypatch.setattr(
        storage,
        "_rename_directory_no_replace",
        create_empty_target_then_rename,
    )

    with pytest.raises(MarketPartitionConflictError, match="failed verification"):
        _publish_bars(tmp_path)

    assert len(raced_target) == 1
    assert raced_target[0].is_dir()
    assert raced_target[0].stat().st_ino == original_inode[0]
    assert not tuple(raced_target[0].iterdir())
    assert not tuple(_layout(tmp_path).staging.iterdir())


def test_publication_failure_cleans_private_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = _layout(tmp_path)

    def fail_write(_table: pa.Table, _path: Path) -> None:
        raise OSError("injected Parquet write failure")

    monkeypatch.setattr(storage, "_write_canonical_parquet", fail_write)
    with pytest.raises(OSError, match="injected"):
        publish_market_partition(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            partition=PARTITION,
            table=market_records_to_arrow_table(_bars(), spec=DAILY_BAR_SPEC),
            context=_context(DAILY_BAR_SPEC, 2),
        )

    assert layout.staging.is_dir()
    assert not tuple(layout.staging.iterdir())
    month_root = layout.silver / "dataset=daily_bar" / "year=2026" / "month=09"
    assert not tuple(month_root.glob("partition_version=*"))


def test_symlinked_month_path_is_rejected_without_writing_outside(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    layout.ensure()
    dataset_root = layout.silver / "dataset=daily_bar"
    dataset_root.mkdir()
    year_root = dataset_root / "year=2026"
    year_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (year_root / "month=09").symlink_to(outside, target_is_directory=True)

    with pytest.raises(MarketPartitionStorageError, match="symbolic link"):
        publish_market_partition(
            layout=layout,
            spec=DAILY_BAR_SPEC,
            partition=PARTITION,
            table=market_records_to_arrow_table(_bars(), spec=DAILY_BAR_SPEC),
            context=_context(DAILY_BAR_SPEC, 2),
        )
    assert not tuple(outside.iterdir())
    assert not tuple(layout.staging.iterdir())


def test_logical_hash_ignores_arrow_chunking_and_parquet_compression(
    tmp_path: Path,
) -> None:
    table = market_records_to_arrow_table(_bars(), spec=DAILY_BAR_SPEC)
    chunked = pa.Table.from_batches(table.to_batches(max_chunksize=1))
    zstd_path = tmp_path / "zstd.parquet"
    snappy_path = tmp_path / "snappy.parquet"
    pq.write_table(chunked, zstd_path, compression="zstd", row_group_size=1)
    pq.write_table(table.combine_chunks(), snappy_path, compression="snappy")

    expected = canonical_market_table_content_hash(table, spec=DAILY_BAR_SPEC)
    assert canonical_market_table_content_hash(chunked, spec=DAILY_BAR_SPEC) == expected
    assert (
        canonical_market_table_content_hash(pq.read_table(zstd_path), spec=DAILY_BAR_SPEC)
        == expected
    )
    assert (
        canonical_market_table_content_hash(pq.read_table(snappy_path), spec=DAILY_BAR_SPEC)
        == expected
    )
    assert zstd_path.read_bytes() != snappy_path.read_bytes()


def _rewrite_partition_parquet(
    published: PublishedMarketPartition,
    table: pa.Table,
) -> PartitionRef:
    parquet_path = published.parquet_paths[0]
    storage._write_canonical_parquet(table, parquet_path)
    file_ref = ParquetFileRef(
        path=parquet_path.name,
        size_bytes=parquet_path.stat().st_size,
        row_count=table.num_rows,
        sha256=hashlib.sha256(parquet_path.read_bytes()).hexdigest(),
    )
    return _rewrite_partition_manifest(published, {"files": (file_ref,)})


def _rewrite_partition_manifest(
    published: PublishedMarketPartition,
    updates: dict[str, object],
) -> PartitionRef:
    payload = published.manifest.model_dump(mode="python")
    if "size_bytes" in updates or "sha256" in updates:
        original = published.manifest.files[0]
        file_payload = original.model_dump(mode="python")
        file_payload.update(updates)
        payload["files"] = (ParquetFileRef.model_validate(file_payload),)
    else:
        payload.update(updates)
    manifest = PartitionManifest.model_validate(payload)
    version = manifest.partition_version
    published.manifest_path.write_bytes(canonical_json_bytes(manifest))
    target = published.version_directory.parent / f"partition_version={version}"
    published.version_directory.rename(target)
    reference = PartitionRef(
        partition=manifest.partition,
        partition_version=version,
        partition_content_hash=manifest.partition_content_hash,
        manifest=ManifestRef(
            path=(
                f"dataset={manifest.dataset.value}/year={manifest.partition.year}/"
                f"month={manifest.partition.month:02d}/partition_version={version}/"
                "partition-manifest.json"
            ),
            sha256=version,
        ),
        row_count=manifest.row_count,
        min_date=manifest.min_date,
        max_date=manifest.max_date,
    )
    return reference
