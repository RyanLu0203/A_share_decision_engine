"""Publish bounded observed CSMAR trading data through the existing P2 chain."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.csmar_status import SessionStatusEvidence
from ashare_decision_engine.data.normalizers.csmar_market import (
    CSMAR_DAILY_OBSERVED_V1,
    CSMAR_SUSPENSION_OBSERVED_V1,
    normalize_csmar_daily_bars,
    normalize_csmar_suspensions,
)
from ashare_decision_engine.data.providers.csmar_trading import (
    PROFILE,
    canonical_bytes,
    observed_result,
)
from ashare_decision_engine.data.quality import QualityIssue, QualityReport, QualitySeverity
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.catalog import connect_state_database, initialize_state_database
from ashare_decision_engine.storage.csmar_contract import _folder, _write, load_batch
from ashare_decision_engine.storage.csmar_coverage import batch_scope
from ashare_decision_engine.storage.csmar_status import _hashed
from ashare_decision_engine.storage.csmar_trading_sources import _probe, audit_trading_sources
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    SUSPENSION_SPEC,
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
    ProviderRunStart,
    fail_provider_run,
    register_market_dataset_commit,
    start_provider_run,
)

DDL = """
CREATE TABLE IF NOT EXISTS csmar.trading_source_capture (
    capture_sha256 text PRIMARY KEY CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'csmar.observed-trading-projection.v1'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 4194304),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def _capture(connection: Any, payload: dict[str, Any]) -> str:
    raw = canonical_bytes(payload)
    digest = hashlib.sha256(raw).hexdigest()
    observed = datetime.fromisoformat(payload["closure_observed_at"])
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.trading_source_capture (capture_sha256,profile,source_bytes,observed_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (digest, PROFILE, raw, observed))
        row = connection.execute("SELECT source_bytes,observed_at FROM csmar.trading_source_capture WHERE capture_sha256=%s", (digest,)).fetchone()
        if row is None or bytes(row[0]) != raw or row[1] != observed:
            raise ValueError("CSMAR source capture replay mismatch")
    return digest


def _quality(dataset: DatasetName, rows: int) -> QualityReport:
    return QualityReport(dataset=dataset, row_count=rows, issues=(QualityIssue(
        code="BOUNDED_OBSERVED_RESEARCH_SCOPE", severity=QualitySeverity.WARNING,
        message="One SZSE security, observed availability only; full universe and independent event population remain unaccepted.",
    ),))


def publish_observed_trading(
    connection: Any, root: Path, session_sha: str, daily_sha: str, event_sha: str,
) -> dict[str, Any]:
    """Preserve source bytes in PostgreSQL, then publish/replay two P2 roots.

    This is source admission for a named research scope, never full-market or
    historical-PIT authorization. Existing legacy SQL rows remain untouched.
    """
    settings = load_settings(root / "configs/default.yaml")
    layout = LakeLayout.from_settings(settings, repo_root=root)
    layout.ensure()
    inputs = {"session": session_sha, "daily": daily_sha, "event": event_sha}
    identity = hashlib.sha256(canonical_bytes(inputs)).hexdigest()
    receipt_path = _folder(root) / f"p2-trading-{identity}.json"
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_bytes())
        if canonical_bytes(receipt) != receipt_path.read_bytes() or receipt["inputs"] != inputs:
            raise ValueError("CSMAR P2 receipt changed")
        for name, value in receipt["datasets"].items():
            spec = DAILY_BAR_SPEC if name == "daily_bar" else SUSPENSION_SPEC
            verify_market_dataset_replay(layout.root, ManifestRef.model_validate(value["reference"]), spec=spec)
        # SQL is source truth, not a fallback to the private file.
        row = connection.execute("SELECT source_bytes FROM csmar.trading_source_capture WHERE capture_sha256=%s", (receipt["capture_sha256"],)).fetchone()
        if row is None or hashlib.sha256(bytes(row[0])).hexdigest() != receipt["capture_sha256"]:
            raise ValueError("CSMAR PostgreSQL capture missing or changed")
        return cast(dict[str, Any], receipt)
    audit = audit_trading_sources(connection, root, session_sha, daily_sha, event_sha)
    if audit["status"] != "SCOPED_SOURCE_VALIDATED":
        raise ValueError("CSMAR source comparison blocks P2 publication")
    evidence = SessionStatusEvidence.model_validate_json(_hashed(root, "session-status-evidence", session_sha))
    batch, _ = load_batch(connection, evidence.batch_id)
    symbol, start, end = batch_scope(batch)
    payload = {"profile": PROFILE, "daily_probe": _probe(root, daily_sha)[0],
               "event_probe": _probe(root, event_sha)[0],
               "legacy_snapshot": json.loads(_hashed(root, "suspension-probe", evidence.probe_sha256))["snapshot"],
               "calendar_hex": _hashed(root, "szse-source", evidence.calendar_sha256, 1_048_576).hex(),
               "closure_observed_at": datetime.now(UTC).isoformat(), "source_audit_sha256": audit["audit_sha256"]}
    # Build/validate both projections before persisting anything.
    daily = observed_result(payload, dataset=DatasetName.DAILY_BAR, symbol=symbol, start=start, end=end)
    suspension = observed_result(payload, dataset=DatasetName.SUSPENSION, symbol=symbol, start=start, end=end)
    projections = ((DAILY_BAR_SPEC, daily, normalize_csmar_daily_bars(daily).records, CSMAR_DAILY_OBSERVED_V1),
                   (SUSPENSION_SPEC, suspension, normalize_csmar_suspensions(suspension).records, CSMAR_SUSPENSION_OBSERVED_V1))
    capture = _capture(connection, payload)
    code_hash = hashlib.sha256(b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py")))).hexdigest()
    code_version, config_hash = f"working-tree.{code_hash}", settings_sha256(settings)
    state = connect_state_database(layout.state_db)
    datasets = {}
    active_run = None
    active_rows = 0
    try:
        initialize_state_database(state)
        for spec, result, records, version in projections:
            now = datetime.now(UTC)
            bronze = publish_bronze_result(layout=layout, result=result)
            table = market_records_to_arrow_table(cast(tuple[MarketRecord, ...], records), spec=spec)
            parent = state.execute("SELECT last_dataset_version FROM watermarks WHERE dataset = ?", (spec.dataset.value,)).fetchone()
            parent_version = None if parent is None else str(parent["last_dataset_version"])
            quality = _quality(spec.dataset, len(records))
            start_provider_run(state, ProviderRunStart(run_id=result.request_id, provider="csmar", dataset=spec.dataset,
                request_hash=result.request_fingerprint, started_at=result.observed_at, code_commit=code_version,
                config_hash=config_hash, expected_rows=len(records)))
            active_run, active_rows = result.request_id, len(records)
            partition = PartitionKey(year=start.year, month=start.month)
            published = publish_market_batch(layout=layout, spec=spec, table=table, quality_report=quality,
                context=MarketBatchWriteContext(normalizer_version=version, created_at=now,
                    source_runs=(bronze.source_lineage,), primary_run_id=result.request_id,
                    parent_dataset_version=parent_version,
                    scope=BatchScope(start_date=start, end_date=end, symbols=(symbol,), full_expected_universe=False,
                                     affected_partitions=(partition,), expected_universe_snapshot=None),
                    daily_completeness=None, expected_rows=len(records), code_commit=code_version, config_hash=config_hash))
            # Existing months are upserted, retaining previous accepted source rows.
            prior_rows = 0
            total_rows = len(records)
            if parent_version is not None:
                parent_ref = ManifestRef(path=f"_metadata/dataset={spec.dataset.value}/commits/dataset_version={parent_version}/manifest.json", sha256=parent_version)
                replayed = verify_market_dataset_replay(layout.root, parent_ref, spec=spec)
                head = cast(DatasetCommitManifest, replayed.history.generations[0].commit.manifest)
                prior_rows_all = [row for ref in head.partitions for row in load_market_partition(layout.silver, ref, spec=spec).table.to_pylist()]
                incoming_keys = {tuple(row[key] for key in spec.primary_key) for row in table.to_pylist()}
                prior_rows = sum(1 for row in prior_rows_all if partition.contains(row[spec.date_column]) and tuple(row[key] for key in spec.primary_key) not in incoming_keys)
                total_rows += sum(1 for row in prior_rows_all if tuple(row[key] for key in spec.primary_key) not in incoming_keys)
            materialized = materialize_market_batch_commit(layout=layout, spec=spec, batch=published, accepted_table=table,
                operation=DatasetOperation.UPSERT if parent_version else DatasetOperation.APPEND,
                partition_quality_reports={partition: _quality(spec.dataset, prior_rows + len(records))},
                commit_quality_report=_quality(spec.dataset, total_rows), partition_created_at=now, commit_created_at=now)
            committed = materialized.commit
            register_market_dataset_commit(state, committed, data_root=layout.root, spec=spec,
                primary_run_id=result.request_id, ended_at=datetime.now(UTC), received_rows=len(records),
                accepted_rows=len(records), rejected_rows=0, primary_source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
                last_successful_event_date=end)
            datasets[spec.dataset.value] = {"reference": committed.ref.model_dump(mode="json"),
                                             "accepted_rows": len(records), "dataset_rows": total_rows,
                                             "normalizer_version": version, "run_id": result.request_id}
            active_run = None
    except Exception:
        if active_run is not None:
            fail_provider_run(state, run_id=active_run, ended_at=datetime.now(UTC),
                error_category="CSMAR_PUBLICATION_FAILED", received_rows=active_rows,
                accepted_rows=0, rejected_rows=active_rows)
        raise
    finally:
        state.close()
    receipt = {"format": "csmar.p2-observed-trading-receipt.v1", "inputs": inputs,
               "capture_sha256": capture, "source_audit_sha256": audit["audit_sha256"],
               "scope": audit["scope"], "available_at": payload["closure_observed_at"], "datasets": datasets,
               "status": "BOUNDED_P2_PUBLISHED", "p3_complete": False, "policy_use_authorized": False,
               "actionable": False, "execution_authorized": False}
    _write(_folder(root), receipt_path.name, canonical_bytes(receipt))
    return receipt
