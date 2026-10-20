from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal

import pyarrow as pa
import pytest

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.normalizers import (
    BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION,
    TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
    normalize_tushare_daily_bars,
)
from ashare_decision_engine.data.providers import (
    BAOSTOCK_DAILY_FIELDS,
    TUSHARE_DAILY_FIELDS,
)
from ashare_decision_engine.data.quality import QualityReport
from ashare_decision_engine.storage.bronze import (
    PublishedBronzeResult,
    publish_bronze_result,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchWriteContext,
    PublishedMarketBatch,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_commit import (
    MarketDatasetCommitIntegrityError,
    MarketDatasetCommitWriteContext,
    publish_market_dataset_commit,
)
from ashare_decision_engine.storage.market_materializer import (
    MarketMaterializationIntegrityError,
    MaterializedMarketBatchCommit,
    materialize_market_batch_commit,
)
from ashare_decision_engine.storage.market_replay import (
    MarketDatasetReplayIntegrityError,
    verify_market_dataset_replay,
)
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DatasetOperation,
    PartitionKey,
    ReconciledBatchManifest,
)

TRADE_DATE = date(2026, 9, 1)
OBSERVED_AT = datetime(2026, 9, 1, 7, 10, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 1, 8, tzinfo=UTC)
PRIMARY_RUN_ID = "primary-boundary"
SECONDARY_RUN_ID = "secondary-boundary"
SYMBOL = "600000.SH"

PRIMARY_ROW: dict[str, object] = {
    "ts_code": SYMBOL,
    "trade_date": "20260901",
    "open": "10.10",
    "high": "10.80",
    "low": "9.90",
    "close": "10.50",
    "pre_close": "10.00",
    "vol": "1000",
    "amount": "1040",
}
SECONDARY_ROW: dict[str, object] = {
    "date": "2026-09-01",
    "code": "sh.600000",
    "open": "10.10",
    "high": "10.80",
    "low": "9.90",
    "close": "10.50",
    "preclose": "10.00",
    "volume": "100000",
    "amount": "1040000",
    "adjustflag": "3",
    "tradestatus": "1",
}


@dataclass(frozen=True, slots=True)
class _ReconciledChain:
    layout: LakeLayout
    table: pa.Table
    batch: PublishedMarketBatch
    materialized: MaterializedMarketBatchCommit
    secondary: PublishedBronzeResult


def _layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(
        root=tmp_path / "data",
        artifacts_root=tmp_path / "artifacts",
        state_db=tmp_path / "data/state/state.sqlite3",
    )


def _provider_result(
    *,
    provider: Literal["tushare", "baostock"],
    run_id: str,
) -> ProviderResult:
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=TRADE_DATE,
        end_date=TRADE_DATE,
        symbols=(SYMBOL,),
        options=({} if provider == "tushare" else {"frequency": "d", "adjustflag": "3"}),
    )
    row = PRIMARY_ROW if provider == "tushare" else SECONDARY_ROW
    return ProviderResult(
        provider=provider,
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_fingerprint=request_fingerprint(request),
        observed_at=OBSERVED_AT,
        source_columns=(
            tuple(TUSHARE_DAILY_FIELDS.split(","))
            if provider == "tushare"
            else tuple(BAOSTOCK_DAILY_FIELDS.split(","))
        ),
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=(row,),
        request_id=run_id,
        source_schema_version=(
            "tushare.daily.unadjusted.source.v1"
            if provider == "tushare"
            else BAOSTOCK_DAILY_SOURCE_SCHEMA_VERSION
        ),
    )


def _publish_reconciled_chain(tmp_path: Path) -> _ReconciledChain:
    layout = _layout(tmp_path)
    primary = publish_bronze_result(
        layout=layout,
        result=_provider_result(provider="tushare", run_id=PRIMARY_RUN_ID),
    )
    secondary = publish_bronze_result(
        layout=layout,
        result=_provider_result(provider="baostock", run_id=SECONDARY_RUN_ID),
    )
    source_runs = tuple(
        sorted(
            (primary.source_lineage, secondary.source_lineage),
            key=lambda source: source.sort_key,
        )
    )
    table = market_records_to_arrow_table(
        normalize_tushare_daily_bars(primary.result).records,
        spec=DAILY_BAR_SPEC,
    )
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=QualityReport(dataset=DatasetName.DAILY_BAR, row_count=1),
        context=MarketBatchWriteContext(
            normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
            created_at=CREATED_AT,
            source_runs=source_runs,
            primary_run_id=PRIMARY_RUN_ID,
            parent_dataset_version=None,
            scope=BatchScope(
                start_date=TRADE_DATE,
                end_date=TRADE_DATE,
                affected_partitions=(PartitionKey(year=2026, month=9),),
                expected_universe_snapshot=None,
                symbols=(SYMBOL,),
                full_expected_universe=False,
            ),
            daily_completeness=None,
            expected_rows=1,
            code_commit="commit-boundary",
            config_hash="config-boundary",
            reconciliation_secondary_run_id=SECONDARY_RUN_ID,
        ),
    )
    materialized = materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            PartitionKey(year=2026, month=9): QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=1,
            )
        },
        commit_quality_report=QualityReport(
            dataset=DatasetName.DAILY_BAR,
            row_count=1,
        ),
        partition_created_at=CREATED_AT + timedelta(hours=1),
        commit_created_at=CREATED_AT + timedelta(hours=2),
    )
    return _ReconciledChain(
        layout=layout,
        table=table,
        batch=batch,
        materialized=materialized,
        secondary=secondary,
    )


def _damage(path: Path, mode: Literal["missing", "tampered"]) -> None:
    if mode == "missing":
        path.unlink()
    else:
        path.write_bytes(b"{}")


def test_public_replay_exposes_one_deduplicated_reconciliation_attestation(
    tmp_path: Path,
) -> None:
    chain = _publish_reconciled_chain(tmp_path)

    replay = verify_market_dataset_replay(
        chain.layout.root,
        chain.materialized.commit.ref,
        spec=DAILY_BAR_SPEC,
    )

    assert isinstance(chain.batch.manifest, ReconciledBatchManifest)
    assert len(replay.reconciliation_attestations) == 1
    attestation = replay.reconciliation_attestations[0]
    assert attestation.reference == chain.batch.reference
    assert attestation.attestation.reference == chain.batch.manifest.reconciliation.artifact
    assert attestation.attestation.artifact == chain.batch.reconciliation.artifact
    assert attestation.attestation.secondary_bronze.reference == chain.secondary.reference
    assert len(
        {
            (
                item.attestation.reference.path,
                item.attestation.reference.sha256,
            )
            for item in replay.reconciliation_attestations
        }
    ) == len(replay.reconciliation_attestations)


@pytest.mark.parametrize("mode", ["missing", "tampered"])
def test_replay_fails_closed_when_reconciliation_artifact_is_damaged(
    tmp_path: Path,
    mode: Literal["missing", "tampered"],
) -> None:
    chain = _publish_reconciled_chain(tmp_path)
    assert isinstance(chain.batch.manifest, ReconciledBatchManifest)
    artifact_path = chain.layout.silver / chain.batch.manifest.reconciliation.artifact.path
    _damage(artifact_path, mode)

    with pytest.raises(MarketDatasetReplayIntegrityError):
        verify_market_dataset_replay(
            chain.layout.root,
            chain.materialized.commit.ref,
            spec=DAILY_BAR_SPEC,
        )


@pytest.mark.parametrize("mode", ["missing", "tampered"])
def test_replay_fails_closed_when_secondary_bronze_is_damaged(
    tmp_path: Path,
    mode: Literal["missing", "tampered"],
) -> None:
    chain = _publish_reconciled_chain(tmp_path)
    _damage(chain.secondary.payload_path, mode)

    with pytest.raises(MarketDatasetReplayIntegrityError):
        verify_market_dataset_replay(
            chain.layout.root,
            chain.materialized.commit.ref,
            spec=DAILY_BAR_SPEC,
        )


@pytest.mark.parametrize("damaged", ["artifact", "secondary-bronze"])
def test_materializer_and_commit_reverify_reconciliation_dependencies(
    tmp_path: Path,
    damaged: Literal["artifact", "secondary-bronze"],
) -> None:
    chain = _publish_reconciled_chain(tmp_path)
    assert isinstance(chain.batch.manifest, ReconciledBatchManifest)
    if damaged == "artifact":
        target = chain.layout.silver / chain.batch.manifest.reconciliation.artifact.path
    else:
        target = chain.secondary.payload_path
    _damage(target, "tampered")

    with pytest.raises(MarketMaterializationIntegrityError):
        materialize_market_batch_commit(
            layout=chain.layout,
            spec=DAILY_BAR_SPEC,
            batch=chain.batch,
            accepted_table=chain.table,
            operation=DatasetOperation.APPEND,
            partition_quality_reports={
                PartitionKey(year=2026, month=9): QualityReport(
                    dataset=DatasetName.DAILY_BAR,
                    row_count=1,
                )
            },
            commit_quality_report=QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=1,
            ),
            partition_created_at=CREATED_AT + timedelta(hours=1),
            commit_created_at=CREATED_AT + timedelta(hours=2),
        )

    with pytest.raises(MarketDatasetCommitIntegrityError):
        publish_market_dataset_commit(
            layout=chain.layout,
            spec=DAILY_BAR_SPEC,
            changed_partitions=chain.materialized.changed_partitions,
            quality_report=QualityReport(
                dataset=DatasetName.DAILY_BAR,
                row_count=1,
            ),
            context=MarketDatasetCommitWriteContext(
                operation=DatasetOperation.APPEND,
                parent_commit=None,
                trigger_batches=(chain.batch.reference,),
                created_at=CREATED_AT + timedelta(hours=2),
                normalizer_version=TUSHARE_DAILY_PRIMARY_ALL_IN_SCOPE_V1,
                code_commit="commit-boundary",
                config_hash="config-boundary",
            ),
        )
