"""Observed market measures → PostgreSQL source bytes → replayable P2 roots."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256
from ashare_decision_engine.data.normalizers.csmar_measures import (
    FACTOR_VERSION,
    INDICATOR_VERSION,
    normalize_adjustment_factors,
    normalize_daily_bars,
    normalize_daily_indicators,
)
from ashare_decision_engine.data.providers.csmar_measures import PROFILE, observed_result
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.quality import QualityIssue, QualityReport, QualitySeverity
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.catalog import connect_state_database, initialize_state_database
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
    DAILY_INDICATOR_SPEC,
    MarketRecord,
    market_records_to_arrow_table,
)
from ashare_decision_engine.storage.market_batch import (
    MarketBatchWriteContext,
    publish_market_batch,
)
from ashare_decision_engine.storage.market_materializer import materialize_market_batch_commit
from ashare_decision_engine.storage.market_replay import verify_market_dataset_replay
from ashare_decision_engine.storage.partitioned_manifest import (
    BatchScope,
    DatasetCommitManifest,
    DatasetOperation,
    ManifestRef,
    PartitionKey,
)
from ashare_decision_engine.storage.partitioned_market import load_market_partition
from ashare_decision_engine.storage.registry import (
    MARKET_BACKFILL_POLICY_VERSION,
    ProviderRunStart,
    fail_provider_run,
    register_market_backfill_commit,
    register_market_dataset_commit,
    start_provider_run,
)

DDL = """
CREATE TABLE IF NOT EXISTS csmar.market_measures_capture (
    capture_sha256 text PRIMARY KEY CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'csmar.observed-market-measures.v1'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 4194304),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def load_source(root: Path, digest: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid measures source digest")
    raw = _read(_folder(root)/f"measures-source-{digest}.json", 4_194_304)
    payload = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != digest or canonical_bytes(payload) != raw:
        raise ValueError("measures source identity changed")
    return cast(dict[str, Any], payload)


def _capture(connection: Any, payload: dict[str, Any]) -> str:
    raw = canonical_bytes(payload)
    if len(raw) > 4_194_304:
        raise ValueError("measures closure exceeds storage budget")
    digest = hashlib.sha256(raw).hexdigest()
    observed = datetime.fromisoformat(payload["observed_at"])
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.market_measures_capture (capture_sha256,profile,source_bytes,observed_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (digest, PROFILE, raw, observed))
        row = connection.execute("SELECT source_bytes,observed_at FROM csmar.market_measures_capture WHERE capture_sha256=%s", (digest,)).fetchone()
        if row is None or bytes(row[0]) != raw or row[1] != observed:
            raise ValueError("PostgreSQL measures source replay mismatch")
    return digest


def _quality(dataset: DatasetName, rows: int) -> QualityReport:
    return QualityReport(dataset=dataset, row_count=rows, issues=(QualityIssue(
        code="BOUNDED_OBSERVED_MEASURES_SCOPE", severity=QualitySeverity.WARNING,
        message="000001 normal sessions only; observed PIT, no whole-market, suspension population or historical-publication acceptance.",
    ),))


def publish_measures(
    connection: Any, root: Path, payload: dict[str, Any], *, backfill: bool = False,
) -> dict[str, Any]:
    """Offline replay/publication. Same closure replays its receipt, never rolls back a head."""
    if type(backfill) is not bool:
        raise TypeError("backfill must be a bool")
    settings = load_settings(root/"configs/default.yaml")
    layout = LakeLayout.from_settings(settings, repo_root=root)
    layout.ensure()
    # Manual bytes, not a caller-supplied label, establish the retained unit evidence.
    folder = _folder(root)
    manual = _read(folder/f"manual-{MANUAL_SHA256}.pdf", 16_777_216)
    if hashlib.sha256(manual).hexdigest() != MANUAL_SHA256 or not manual.startswith(b"%PDF-"):
        raise ValueError("pinned unit manual missing or changed")
    request = payload["daily_probe"]["request"]
    start, end = date.fromisoformat(request["startTime"]), date.fromisoformat(request["endTime"])
    # Quotes are an input cross-check only. Existing daily-bar history belongs
    # to its original immutable normalizer, not a silent version transition.
    normalize_daily_bars(observed_result(payload, dataset=DatasetName.DAILY_BAR,
                                        symbol="000001.SZ", start=start, end=end))
    projections = []
    for spec, normalizer, version in (
        (ADJUSTMENT_FACTOR_SPEC, normalize_adjustment_factors, FACTOR_VERSION),
        (DAILY_INDICATOR_SPEC, normalize_daily_indicators, INDICATOR_VERSION),
    ):
        result = observed_result(payload, dataset=spec.dataset, symbol="000001.SZ", start=start, end=end)
        records = normalizer(result).records
        table = market_records_to_arrow_table(cast(tuple[MarketRecord, ...], records), spec=spec)
        projections.append((spec, result, table, version))
    digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
    prefix = "p2-measures-backfill" if backfill else "p2-measures"
    opposite = "p2-measures" if backfill else "p2-measures-backfill"
    if (folder/f"{opposite}-{digest}.json").exists():
        raise ValueError("measures source already published under another registration policy")
    _capture(connection, payload)
    receipt_path = folder/f"{prefix}-{digest}.json"
    if receipt_path.exists():
        raw = _read(receipt_path, 131_072)
        receipt = json.loads(raw)
        if canonical_bytes(receipt) != raw or receipt["capture_sha256"] != digest:
            raise ValueError("measures receipt changed")
        if backfill and receipt.get("registration_policy") != MARKET_BACKFILL_POLICY_VERSION:
            raise ValueError("measures backfill receipt policy changed")
        for spec, result, _, _ in projections:
            replay = verify_market_dataset_replay(layout.root, ManifestRef.model_validate(receipt["datasets"][spec.dataset.value]["reference"]), spec=spec)
            if not any(item.result == result for item in replay.bronze_results):
                raise ValueError("measures receipt does not replay its exact source")
        return cast(dict[str, Any], receipt)
    code = "working-tree."+hashlib.sha256(b"".join(p.read_bytes() for p in sorted((root/"src").rglob("*.py")))).hexdigest()
    config = settings_sha256(settings)
    state = connect_state_database(layout.state_db)
    active = None
    active_count = 0
    datasets = {}
    try:
        initialize_state_database(state)
        for spec, result, table, version in projections:
            now = datetime.now(UTC)
            bronze = publish_bronze_result(layout=layout, result=result)
            prior = state.execute("SELECT last_dataset_version FROM watermarks WHERE dataset=?", (spec.dataset.value,)).fetchone()
            parent = None if prior is None else str(prior["last_dataset_version"])
            partition = PartitionKey(year=start.year, month=start.month)
            incoming_keys = {tuple(row[key] for key in spec.primary_key) for row in table.to_pylist()}
            retained = []
            if parent is not None:
                ref = ManifestRef(path=f"_metadata/dataset={spec.dataset.value}/commits/dataset_version={parent}/manifest.json", sha256=parent)
                replayed = verify_market_dataset_replay(layout.root, ref, spec=spec)
                head = cast(DatasetCommitManifest, replayed.history.generations[0].commit.manifest)
                retained = [row for item in head.partitions for row in load_market_partition(layout.silver, item, spec=spec).table.to_pylist()
                            if tuple(row[key] for key in spec.primary_key) not in incoming_keys]
            total = len(retained)+table.num_rows
            partition_rows = table.num_rows+sum(partition.contains(row[spec.date_column]) for row in retained)
            start_provider_run(state, ProviderRunStart(run_id=result.request_id, provider="csmar", dataset=spec.dataset,
                request_hash=result.request_fingerprint, started_at=result.observed_at, code_commit=code,
                config_hash=config, expected_rows=table.num_rows))
            active, active_count = result.request_id, table.num_rows
            batch = publish_market_batch(layout=layout, spec=spec, table=table,
                quality_report=_quality(spec.dataset, table.num_rows), context=MarketBatchWriteContext(
                    normalizer_version=version, created_at=now, source_runs=(bronze.source_lineage,), primary_run_id=result.request_id,
                    parent_dataset_version=parent, scope=BatchScope(start_date=start, end_date=end, symbols=("000001.SZ",),
                        full_expected_universe=False, expected_universe_snapshot=None, affected_partitions=(partition,)),
                    daily_completeness=None, expected_rows=table.num_rows, code_commit=code, config_hash=config))
            committed = materialize_market_batch_commit(layout=layout, spec=spec, batch=batch, accepted_table=table,
                operation=DatasetOperation.UPSERT if parent else DatasetOperation.APPEND,
                partition_quality_reports={partition: _quality(spec.dataset, partition_rows)},
                commit_quality_report=_quality(spec.dataset, total), partition_created_at=now, commit_created_at=now).commit
            register = register_market_backfill_commit if backfill else register_market_dataset_commit
            register(state, committed, data_root=layout.root, spec=spec,
                primary_run_id=result.request_id, ended_at=datetime.now(UTC), received_rows=table.num_rows,
                accepted_rows=table.num_rows, rejected_rows=0,
                primary_source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
                last_successful_event_date=max(table.column(spec.date_column).to_pylist()))
            datasets[spec.dataset.value] = {"reference": committed.ref.model_dump(mode="json"),
                                           "accepted_rows": table.num_rows, "dataset_rows": total,
                                           "normalizer_version": version, "run_id": result.request_id}
            active = None
    except Exception:
        if active is not None:
            fail_provider_run(state, run_id=active, ended_at=datetime.now(UTC), error_category="CSMAR_MEASURES_PUBLICATION_FAILED",
                              received_rows=active_count, accepted_rows=0, rejected_rows=active_count)
        raise
    finally:
        state.close()
    receipt = {"format": "csmar.p2-measures-receipt.v1", "capture_sha256": digest, "datasets": datasets,
               "available_at": payload["observed_at"], "scope": {"symbol": "000001.SZ", "start": str(start), "end": str(end)},
               "status": "BOUNDED_P2_PUBLISHED", "p3_complete": False, "actionable": False, "execution_authorized": False}
    if backfill:
        receipt.update(format="csmar.p2-measures-backfill-receipt.v1", registration_policy=MARKET_BACKFILL_POLICY_VERSION)
    _write(folder, receipt_path.name, canonical_bytes(receipt))
    return receipt
