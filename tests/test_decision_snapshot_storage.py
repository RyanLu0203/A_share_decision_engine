from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel

import ashare_decision_engine.storage.decision_snapshot as snapshot_storage
from ashare_decision_engine.data.announcements import AnnouncementDocumentMetadata
from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.corporate_actions import (
    CorporateActionRecord,
    CorporateActionSchedule,
)
from ashare_decision_engine.data.decision_snapshot import (
    canonical_decision_input_snapshot_bytes,
    create_decision_input_snapshot,
)
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.quality import QualityReport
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
    validate_calendar_coverage,
)
from ashare_decision_engine.storage.announcements import (
    publish_announcement_metadata_history,
)
from ashare_decision_engine.storage.catalog import (
    connect_legacy_state_database,
    initialize_state_database,
)
from ashare_decision_engine.storage.corporate_actions import (
    publish_corporate_action_history,
)
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionProjectionProfile,
    DecisionSnapshotIntegrityError,
    DecisionSnapshotSource,
    build_decision_input_snapshot,
    decision_input_snapshot_reference,
    load_decision_input_snapshot,
    write_decision_input_snapshot,
)
from ashare_decision_engine.storage.fundamentals import (
    publish_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market_batch import (
    MarketBatchWriteContext,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_materializer import (
    materialize_market_batch_commit,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
)
from ashare_decision_engine.storage.reference import (
    publish_industry_membership_history,
    publish_industry_taxonomy,
    publish_security_master_history,
    publish_trading_calendar,
)
from ashare_decision_engine.storage.silver import (
    PublishedSilverDataset,
    SilverWriteContext,
)
from ashare_decision_engine.storage.snapshot_registry import (
    register_decision_input_snapshot,
)
from ashare_decision_engine.storage.universe import load_expected_universe_snapshot
from ashare_decision_engine.storage.universe_artifact import (
    write_expected_universe_artifact,
)
from test_event_storage import (
    _announcement,
    _cash_action,
)
from test_event_storage import (
    _context as event_context,
)
from test_fundamental_storage import _context as fundamental_context
from test_fundamental_storage import _fact as fundamental_fact
from test_industry_membership_storage import _context as member_context
from test_industry_membership_storage import _pit as member_pit
from test_industry_membership_storage import _record as member_record
from test_market_normalization import CASES
from test_market_normalization import _derive as market_derive
from test_market_normalization import _load as market_load
from test_market_normalization import _result as market_result

_DECISION_TIME = datetime(2026, 9, 3, tzinfo=UTC)
_DECISION_DATE = date(2026, 9, 3)
_MARKET_DATE = date(2026, 9, 1)
_MARKET_BATCH_TIME = datetime(2026, 9, 2, 8, tzinfo=UTC)


class _PitRow(BaseModel):
    pit: PITMetadata


class _NoPitRow(BaseModel):
    value: str


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _silver_context(
    provider: str,
    *,
    created_at: datetime = datetime(2026, 9, 2, tzinfo=UTC),
) -> SilverWriteContext:
    return SilverWriteContext(
        run_ids=(f"run-{provider}",),
        providers=(provider,),
        request_fingerprints=(f"request-{provider}",),
        source_schema_fingerprints=(f"schema-{provider}",),
        code_commit="commit-e2e",
        config_hash="config-e2e",
        created_at=created_at,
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


def _silver_reference(
    layout: LakeLayout,
    published: PublishedSilverDataset,
) -> ManifestRef:
    return ManifestRef(
        path=published.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=published.manifest_sha256,
    )


def _publish_real_input_closure(
    layout: LakeLayout,
    *,
    universe_exchanges: tuple[Exchange, ...] = (Exchange.SSE, Exchange.SZSE),
    calendar_created_at: datetime = _DECISION_TIME,
    future_corporate_schedule: bool = False,
    security_records: tuple[SecurityMasterRecord, ...] | None = None,
    taxonomy_nodes: tuple[IndustryTaxonomyNode, ...] | None = None,
    membership_records: tuple[IndustryMembershipRecord, ...] | None = None,
    announcement_records: tuple[AnnouncementDocumentMetadata, ...] | None = None,
    market_rows: Mapping[DatasetName, tuple[dict[str, object], ...]] | None = None,
    market_start_date: date = _MARKET_DATE,
    market_end_date: date = _MARKET_DATE,
) -> tuple[tuple[DecisionSnapshotSource, ...], ManifestRef]:
    default_securities = tuple(
        SecurityMasterRecord(
            symbol=symbol,
            provider_symbols=(ProviderSymbol(provider="fixture", symbol=symbol),),
            exchange=exchange,
            board=Board.MAIN,
            list_date=date(2020, 1, 1),
            effective_name=symbol,
            listing_status=ListingStatus.LISTED,
            risk_warning_status=RiskWarningStatus.NORMAL,
            lot_size=100,
            effective_from=date(2020, 1, 1),
            pit=_pit(date(2020, 1, 1)),
        )
        for symbol, exchange in (
            ("000001.SZ", Exchange.SZSE),
            ("600000.SH", Exchange.SSE),
        )
    )
    securities = default_securities if security_records is None else security_records
    security = publish_security_master_history(
        layout=layout,
        records=securities,
        context=_silver_context("fixture"),
    )
    calendar_start_date = min(market_end_date, _DECISION_DATE)
    calendar_dates = tuple(
        calendar_start_date + timedelta(days=offset)
        for offset in range((_DECISION_DATE - calendar_start_date).days + 1)
    )
    calendar_rows = derive_open_session_links(
        tuple(
            TradingSessionRecord(
                exchange=exchange,
                session_date=session_date,
                is_open=session_date.weekday() < 5,
                open_time=(time(9, 30) if session_date.weekday() < 5 else None),
                close_time=(time(15) if session_date.weekday() < 5 else None),
                rule_version="cn-cash-v1",
                pit=_pit(session_date),
            )
            for session_date in calendar_dates
            for exchange in (Exchange.SSE, Exchange.SZSE)
        )
    )
    calendar = publish_trading_calendar(
        layout=layout,
        records=calendar_rows,
        quality_report=validate_calendar_coverage(
            calendar_rows,
            start_date=calendar_start_date,
            end_date=_DECISION_DATE,
            exchanges=(Exchange.SSE, Exchange.SZSE),
        ),
        start_date=calendar_start_date,
        end_date=_DECISION_DATE,
        exchanges=(Exchange.SSE, Exchange.SZSE),
        context=_silver_context("fixture", created_at=calendar_created_at),
    )
    default_taxonomy_nodes = (
        IndustryTaxonomyNode(
            taxonomy="citic",
            taxonomy_version="2024",
            level=1,
            industry_code="10",
            industry_name="银行",
            effective_from=date(2024, 1, 1),
            pit=_pit(date(2024, 1, 1)),
        ),
    )
    taxonomy = publish_industry_taxonomy(
        layout=layout,
        nodes=default_taxonomy_nodes if taxonomy_nodes is None else taxonomy_nodes,
        context=_silver_context("fixture"),
    )
    default_memberships = (
        member_record(taxonomy="citic"),
        member_record(
            symbol="000001.SZ",
            taxonomy="citic",
            source_document_reference="licensed://citic/2024/000001",
            pit=member_pit(
                date(2024, 1, 1),
                source_record_id="membership-source-2",
                revision_id="revision-2",
            ),
        ),
    )
    membership = publish_industry_membership_history(
        layout=layout,
        records=default_memberships if membership_records is None else membership_records,
        context=member_context(),
    )
    fundamental = publish_fundamental_fact_history(
        layout=layout,
        records=(fundamental_fact(),),
        context=fundamental_context(
            created_at=datetime(2026, 9, 2, 10, tzinfo=UTC)
        ),
    )
    corporate_record = _cash_action()
    if future_corporate_schedule:
        corporate_record = corporate_record.model_copy(
            update={
                "schedule": CorporateActionSchedule(
                    entitlement_record_date=date(2026, 10, 20),
                    ex_entitlement_date=date(2026, 10, 21),
                    cash_payment_date=date(2026, 10, 23),
                )
            }
        )
    corporate_action = publish_corporate_action_history(
        layout=layout,
        records=(corporate_record,),
        context=event_context(created_at=datetime(2026, 9, 2, 11, tzinfo=UTC)),
    )
    announcement = publish_announcement_metadata_history(
        layout=layout,
        records=(_announcement(),) if announcement_records is None else announcement_records,
        context=event_context(created_at=datetime(2026, 9, 2, 11, tzinfo=UTC)),
    )

    security_ref = _silver_reference(layout, security)
    calendar_ref = _silver_reference(layout, calendar)
    universe = load_expected_universe_snapshot(
        security_master_manifest_path=security.manifest_path,
        security_master_manifest_sha256=security.manifest_sha256,
        calendar_manifest_path=calendar.manifest_path,
        calendar_manifest_sha256=calendar.manifest_sha256,
        decision_time=_DECISION_TIME,
        trade_date=_DECISION_DATE,
        exchanges=universe_exchanges,
    )
    universe_artifact = write_expected_universe_artifact(
        layout.silver,
        universe,
        security_master_manifest=security_ref,
        calendar_manifest=calendar_ref,
    )

    sources = [
        DecisionSnapshotSource(dataset=DatasetName.SECURITY_MASTER, reference=security_ref),
        DecisionSnapshotSource(dataset=DatasetName.TRADING_CALENDAR, reference=calendar_ref),
        DecisionSnapshotSource(
            dataset=DatasetName.INDUSTRY_TAXONOMY,
            reference=_silver_reference(layout, taxonomy),
        ),
        DecisionSnapshotSource(
            dataset=DatasetName.INDUSTRY_MEMBERSHIP,
            reference=_silver_reference(layout, membership),
        ),
        DecisionSnapshotSource(
            dataset=DatasetName.FUNDAMENTAL_PIT,
            reference=_silver_reference(layout, fundamental),
        ),
        DecisionSnapshotSource(
            dataset=DatasetName.CORPORATE_ACTION,
            reference=_silver_reference(layout, corporate_action),
        ),
        DecisionSnapshotSource(
            dataset=DatasetName.ANNOUNCEMENT,
            reference=_silver_reference(layout, announcement),
        ),
    ]

    for index, case in enumerate(CASES):
        run_id = f"run-e2e-{case.dataset.value}"
        custom_rows = None if market_rows is None else market_rows[case.dataset]
        market_symbols = tuple(sorted(record.symbol for record in securities))
        bronze = market_load(
            layout,
            market_result(
                case,
                run_id=run_id,
                rows=custom_rows,
                symbols=None if market_rows is None else market_symbols,
                start_date=market_start_date,
                end_date=market_end_date,
            ),
        )
        partitions = _month_partitions(market_start_date, market_end_date)
        scope = BatchScope(
            start_date=market_start_date,
            end_date=market_end_date,
            affected_partitions=partitions,
            expected_universe_snapshot=None,
            symbols=(case.symbol,) if market_rows is None else market_symbols,
            full_expected_universe=False,
        )
        normalized = market_derive(case, bronze, scope=scope)
        partition_counts = {
            partition: sum(
                1
                for item_date in normalized.table.column("trade_date").to_pylist()
                if partition.contains(item_date)
            )
            for partition in partitions
        }
        batch_created_at = _MARKET_BATCH_TIME + timedelta(minutes=index)
        batch = publish_market_batch(
            layout=layout,
            spec=case.spec,
            table=normalized.table,
            quality_report=QualityReport(
                dataset=case.dataset,
                row_count=normalized.observed_rows,
            ),
            context=MarketBatchWriteContext(
                normalizer_version=case.version,
                created_at=batch_created_at,
                source_runs=(bronze.source_lineage,),
                primary_run_id=run_id,
                parent_dataset_version=None,
                scope=scope,
                daily_completeness=None,
                expected_rows=normalized.observed_rows,
                code_commit="commit-e2e",
                config_hash="config-e2e",
            ),
        )
        materialized = materialize_market_batch_commit(
            layout=layout,
            spec=case.spec,
            batch=batch,
            accepted_table=normalized.table,
            operation=DatasetOperation.APPEND,
            partition_quality_reports={
                partition: QualityReport(dataset=case.dataset, row_count=row_count)
                for partition, row_count in partition_counts.items()
                if row_count > 0
            },
            commit_quality_report=QualityReport(
                dataset=case.dataset,
                row_count=normalized.table.num_rows,
            ),
            partition_created_at=batch_created_at + timedelta(minutes=10),
            commit_created_at=batch_created_at + timedelta(minutes=20),
        )
        sources.append(
            DecisionSnapshotSource(
                dataset=case.dataset,
                reference=materialized.commit.ref,
            )
        )

    return tuple(sources), universe_artifact.ref


def _month_partitions(start_date: date, end_date: date) -> tuple[PartitionKey, ...]:
    cursor = date(start_date.year, start_date.month, 1)
    end_month = date(end_date.year, end_date.month, 1)
    partitions: list[PartitionKey] = []
    while cursor <= end_month:
        partitions.append(PartitionKey(year=cursor.year, month=cursor.month))
        cursor = (
            date(cursor.year + 1, 1, 1)
            if cursor.month == 12
            else date(cursor.year, cursor.month + 1, 1)
        )
    return tuple(partitions)


def _build_snapshot(
    layout: LakeLayout,
    sources: tuple[DecisionSnapshotSource, ...],
    universe_ref: ManifestRef,
    *,
    market_start_date: date = _MARKET_DATE,
    market_end_date: date = _MARKET_DATE,
):
    return build_decision_input_snapshot(
        layout=layout,
        sources=reversed(sources),
        expected_universe_reference=universe_ref,
        decision_time=_DECISION_TIME,
        created_at=_DECISION_TIME + timedelta(minutes=5),
        profile=DecisionProjectionProfile(
            market_start_date=market_start_date,
            market_end_date=market_end_date,
            symbol_history_start_date=date(2023, 1, 1),
            symbol_history_end_date=_DECISION_DATE,
            taxonomy="citic",
            taxonomy_version="2024",
            industry_level=1,
        ),
        code_version="git.e2e",
        config_version="decision-config.v1",
        config_sha256="a" * 64,
    )


def test_real_closure_build_write_load_replay_and_registry_round_trip(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(layout)
    snapshot = _build_snapshot(layout, sources, universe_ref)

    published = write_decision_input_snapshot(layout, snapshot)
    loaded = load_decision_input_snapshot(layout, published.reference)

    assert published.created is True
    assert loaded.snapshot == snapshot
    assert loaded.reference == published.reference
    assert tuple(item.dataset for item in loaded.replay.projections) == tuple(
        sorted((source.dataset for source in sources), key=lambda item: item.value)
    )
    assert all(item.row_count > 0 for item in loaded.replay.projections)
    published.require_storage_attestation(layout)
    loaded.require_storage_attestation(layout)

    connection = connect_legacy_state_database(layout.state_db)
    try:
        initialize_state_database(connection)
        first = register_decision_input_snapshot(
            connection,
            published.reference,
            layout=layout,
        )
        retry = register_decision_input_snapshot(
            connection,
            published.reference,
            layout=layout,
        )
        row = connection.execute(
            """
            SELECT manifest_path, manifest_hash, status
            FROM snapshot_registry
            WHERE snapshot_id = ?
            """,
            (snapshot.snapshot_id,),
        ).fetchone()
    finally:
        connection.close()

    assert first.created_registration is True
    assert retry.created_registration is False
    assert tuple(row) == (
        published.reference.path,
        published.reference.sha256,
        snapshot.readiness_status.value,
    )


@pytest.mark.parametrize("tamper_target", ("manifest", "parquet"))
def test_build_rejects_tampered_silver_root(
    tmp_path: Path,
    tamper_target: str,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(layout)
    security = next(
        source for source in sources if source.dataset is DatasetName.SECURITY_MASTER
    )
    manifest_path = layout.silver.joinpath(*security.reference.path.split("/"))
    target = (
        manifest_path
        if tamper_target == "manifest"
        else next(manifest_path.parent.glob("*.parquet"))
    )
    target.write_bytes(target.read_bytes() + b"tamper")

    with pytest.raises(DecisionSnapshotIntegrityError, match="failed exact replay"):
        _build_snapshot(layout, sources, universe_ref)


def test_build_rejects_missing_market_head_before_replay(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(layout)
    incomplete = tuple(
        source for source in sources if source.dataset is not DatasetName.DAILY_INDICATOR
    )

    with pytest.raises(ValueError, match="exact P3 dataset set"):
        _build_snapshot(layout, incomplete, universe_ref)


def test_load_is_hash_first_and_rejects_externally_rehashed_noncanonical_json(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(layout)
    snapshot = _build_snapshot(layout, sources, universe_ref)
    published = write_decision_input_snapshot(layout, snapshot)
    canonical = published.path.read_bytes()

    published.path.write_bytes(canonical + b"tamper")
    with pytest.raises(DecisionSnapshotIntegrityError, match="byte checksum"):
        load_decision_input_snapshot(layout, published.reference)

    noncanonical = canonical + b"\n"
    published.path.write_bytes(noncanonical)
    rehashed = ManifestRef(
        path=published.reference.path,
        sha256=hashlib.sha256(noncanonical).hexdigest(),
    )
    with pytest.raises(DecisionSnapshotIntegrityError, match="not canonical JSON"):
        load_decision_input_snapshot(layout, rehashed)


def test_load_replays_and_rejects_a_rehashed_declared_projection_mismatch(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(layout)
    snapshot = _build_snapshot(layout, sources, universe_ref)
    original = snapshot.datasets[0]
    changed_projection = original.projection.model_copy(
        update={"projected_content_sha256": "b" * 64}
    )
    changed_binding = original.model_copy(update={"projection": changed_projection})
    changed_bindings = (changed_binding, *snapshot.datasets[1:])
    forged = create_decision_input_snapshot(
        decision_time=snapshot.decision_time,
        created_at=snapshot.created_at,
        code_version=snapshot.code_version,
        config_version=snapshot.config_version,
        config_sha256=snapshot.config_sha256,
        expected_universe=snapshot.expected_universe,
        datasets=changed_bindings,
        module_states=snapshot.module_states,
        supersedes_snapshot_id=snapshot.supersedes_snapshot_id,
    )
    payload = canonical_decision_input_snapshot_bytes(forged)
    reference = decision_input_snapshot_reference(forged)
    target = layout.root.joinpath(*reference.path.split("/"))
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)

    with pytest.raises(
        DecisionSnapshotIntegrityError,
        match="dataset bindings or PIT projections differ",
    ):
        load_decision_input_snapshot(layout, reference)


def test_real_bse_only_empty_universe_never_falls_back_to_global_rows(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(
        layout,
        universe_exchanges=(Exchange.BSE,),
    )
    snapshot = _build_snapshot(layout, sources, universe_ref)
    published = write_decision_input_snapshot(layout, snapshot)
    loaded = load_decision_input_snapshot(layout, published.reference)
    counts = {item.dataset: item.row_count for item in loaded.replay.projections}

    assert loaded.replay.expected_universe.symbols == ()
    assert loaded.replay.expected_universe.covered_exchanges == ()
    assert counts[DatasetName.INDUSTRY_TAXONOMY] == 1
    assert all(
        row_count == 0
        for dataset, row_count in counts.items()
        if dataset is not DatasetName.INDUSTRY_TAXONOMY
    )


def test_build_rejects_artifact_one_microsecond_after_cutoff(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(
        layout,
        calendar_created_at=_DECISION_TIME + timedelta(microseconds=1),
    )

    with pytest.raises(DecisionSnapshotIntegrityError, match="created after decision_time"):
        _build_snapshot(layout, sources, universe_ref)


def test_future_corporate_economic_schedule_is_valid_at_system_cutoff(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    sources, universe_ref = _publish_real_input_closure(
        layout,
        future_corporate_schedule=True,
    )
    snapshot = _build_snapshot(layout, sources, universe_ref)
    published = write_decision_input_snapshot(layout, snapshot)
    corporate_projection = next(
        item
        for item in published.replay.projections
        if item.dataset is DatasetName.CORPORATE_ACTION
    )
    selected = corporate_projection.rows[0]

    assert isinstance(selected, CorporateActionRecord)
    assert selected.schedule.entitlement_record_date > _DECISION_DATE


def test_history_owner_clock_requires_lineage_on_every_record() -> None:
    with pytest.raises(DecisionSnapshotIntegrityError, match="row has no canonical PIT"):
        snapshot_storage._require_history_causal_to_artifact(
            (
                _PitRow(pit=_pit(date(2020, 1, 1))),
                _NoPitRow(value="must-not-hide-behind-the-first-row"),
            ),
            artifact_created_at=datetime(2026, 9, 2, tzinfo=UTC),
            dataset=DatasetName.SECURITY_MASTER,
        )
