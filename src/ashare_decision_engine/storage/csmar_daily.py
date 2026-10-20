"""Publish an exact observed daily closure without synthesizing event batches."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.normalizers.csmar_market import (
    CSMAR_DAILY_OBSERVED_V1,
    normalize_csmar_daily_bars,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes, observed_result
from ashare_decision_engine.storage.bronze import publish_bronze_result
from ashare_decision_engine.storage.catalog import connect_state_database, initialize_state_database
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.csmar_market import _capture, _quality
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.market import DAILY_BAR_SPEC, market_records_to_arrow_table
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


def load_source(root: Path, digest: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid daily source digest")
    raw = _read(_folder(root) / f"trading-source-{digest}.json", 4_194_304)
    payload = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != digest or canonical_bytes(payload) != raw:
        raise ValueError("daily source identity changed")
    return cast(dict[str, Any], payload)


def publish_daily(
    connection: Any, root: Path, payload: dict[str, Any], *, backfill: bool = False,
) -> dict[str, Any]:
    """Replay a native closure, retaining its original daily normalizer and PIT.

    Historical publication is explicit and never advances event freshness. A
    completed receipt replays its original root even after a later head exists.
    Suspension source evidence stays in Bronze; no empty event batch is invented.
    """
    if type(backfill) is not bool:
        raise TypeError("backfill must be a bool")
    settings = load_settings(root / "configs/default.yaml")
    layout = LakeLayout.from_settings(settings, repo_root=root)
    layout.ensure()
    folder = _folder(root)
    request = payload["daily_probe"]["request"]
    start, end = date.fromisoformat(request["startTime"]), date.fromisoformat(request["endTime"])
    result = observed_result(payload, dataset=DatasetName.DAILY_BAR, symbol="000001.SZ", start=start, end=end)
    records = normalize_csmar_daily_bars(result).records
    digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
    mode = "backfill" if backfill else "forward"
    opposite = "forward" if backfill else "backfill"
    if (folder / f"p2-daily-{opposite}-{digest}.json").exists():
        raise ValueError("daily source already published under another registration policy")
    _capture(connection, payload)
    receipt_path = folder / f"p2-daily-{mode}-{digest}.json"
    if receipt_path.exists():
        raw = _read(receipt_path, 131_072)
        receipt = json.loads(raw)
        if canonical_bytes(receipt) != raw or receipt["capture_sha256"] != digest or receipt["mode"] != mode:
            raise ValueError("daily receipt identity changed")
        replay = verify_market_dataset_replay(layout.root, ManifestRef.model_validate(receipt["reference"]), spec=DAILY_BAR_SPEC)
        if not any(item.result == result for item in replay.bronze_results):
            raise ValueError("daily receipt does not replay its exact source")
        return cast(dict[str, Any], receipt)
    table = market_records_to_arrow_table(records, spec=DAILY_BAR_SPEC)
    state = connect_state_database(layout.state_db)
    active = False
    try:
        initialize_state_database(state)
        prior = state.execute("SELECT last_dataset_version FROM watermarks WHERE dataset=?", ("daily_bar",)).fetchone()
        parent = None if prior is None else str(prior["last_dataset_version"])
        retained = []
        incoming = {tuple(row[key] for key in DAILY_BAR_SPEC.primary_key) for row in table.to_pylist()}
        if parent is not None:
            ref = ManifestRef(path=f"_metadata/dataset=daily_bar/commits/dataset_version={parent}/manifest.json", sha256=parent)
            replay = verify_market_dataset_replay(layout.root, ref, spec=DAILY_BAR_SPEC)
            head = cast(DatasetCommitManifest, replay.history.generations[0].commit.manifest)
            if head.normalizer_version != CSMAR_DAILY_OBSERVED_V1:
                raise ValueError("daily publication cannot silently change the source normalizer")
            retained = [row for item in head.partitions for row in load_market_partition(layout.silver, item, spec=DAILY_BAR_SPEC).table.to_pylist()
                        if tuple(row[key] for key in DAILY_BAR_SPEC.primary_key) not in incoming]
        partition = PartitionKey(year=start.year, month=start.month)
        total = len(retained) + len(records)
        partition_count = len(records) + sum(partition.contains(row["trade_date"]) for row in retained)
        now = datetime.now(UTC)
        code = "working-tree." + hashlib.sha256(b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py")))).hexdigest()
        config = settings_sha256(settings)
        bronze = publish_bronze_result(layout=layout, result=result)
        start_provider_run(state, ProviderRunStart(run_id=result.request_id, provider="csmar", dataset=DatasetName.DAILY_BAR,
            request_hash=result.request_fingerprint, started_at=result.observed_at, code_commit=code,
            config_hash=config, expected_rows=len(records)))
        active = True
        batch = publish_market_batch(layout=layout, spec=DAILY_BAR_SPEC, table=table,
            quality_report=_quality(DatasetName.DAILY_BAR, len(records)), context=MarketBatchWriteContext(
                normalizer_version=CSMAR_DAILY_OBSERVED_V1, created_at=now, source_runs=(bronze.source_lineage,),
                primary_run_id=result.request_id, parent_dataset_version=parent,
                scope=BatchScope(start_date=start, end_date=end, symbols=("000001.SZ",), full_expected_universe=False,
                    expected_universe_snapshot=None, affected_partitions=(partition,)),
                daily_completeness=None, expected_rows=len(records), code_commit=code, config_hash=config))
        committed = materialize_market_batch_commit(layout=layout, spec=DAILY_BAR_SPEC, batch=batch, accepted_table=table,
            operation=DatasetOperation.UPSERT if parent else DatasetOperation.APPEND,
            partition_quality_reports={partition: _quality(DatasetName.DAILY_BAR, partition_count)},
            commit_quality_report=_quality(DatasetName.DAILY_BAR, total), partition_created_at=now, commit_created_at=now).commit
        register = register_market_backfill_commit if backfill else register_market_dataset_commit
        register(state, committed, data_root=layout.root, spec=DAILY_BAR_SPEC, primary_run_id=result.request_id,
            ended_at=datetime.now(UTC), received_rows=len(records), accepted_rows=len(records), rejected_rows=0,
            primary_source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
            last_successful_event_date=max(row.trade_date for row in records))
        active = False
        receipt = {"format": "csmar.p2-daily-receipt.v1", "capture_sha256": digest, "mode": mode,
            "registration_policy": MARKET_BACKFILL_POLICY_VERSION if backfill else "forward-only.v1",
            "reference": committed.ref.model_dump(mode="json"), "normalizer_version": CSMAR_DAILY_OBSERVED_V1,
            "run_id": result.request_id, "accepted_rows": len(records), "dataset_rows": total,
            "available_at": payload["closure_observed_at"], "scope": {"symbol": "000001.SZ", "start": str(start), "end": str(end)},
            "status": "BOUNDED_P2_PUBLISHED", "p3_complete": False, "actionable": False, "execution_authorized": False}
        _write(folder, receipt_path.name, canonical_bytes(receipt))
        return receipt
    except Exception:
        if active:
            fail_provider_run(state, run_id=result.request_id, ended_at=datetime.now(UTC), error_category="CSMAR_DAILY_PUBLICATION_FAILED",
                              received_rows=len(records), accepted_rows=0, rejected_rows=len(records))
        raise
    finally:
        state.close()
