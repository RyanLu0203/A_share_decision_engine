"""Register an exact original-income projection without inflating native counts.

This profile replays the original normalization before entering the shared
registry transaction. It preserves the native provider run (two statements)
and independent dataset-version count (six facts). It grants neither full
financial-source acceptance nor a closed P3 input snapshot.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    resolve_silver_reference,
)
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.catalog import connect_state_database, initialize_state_database
from ashare_decision_engine.storage.cninfo_fundamentals import _layout, replay_original_income
from ashare_decision_engine.storage.manifest import load_manifest
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.registry import (
    ProviderRunStart,
    _provider_run,
    _register_reference_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import PublishedSilverDataset
from ashare_decision_engine.storage.state_connection import StateConnection

POLICY = "cninfo.original-income.native-to-facts-registration.v1"


def _reference(digest: str) -> ManifestRef:
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid financial registration digest")
    return ManifestRef(path=f"_metadata/fundamental-registrations/provider=cninfo/registration_sha256={digest}/manifest.json", sha256=digest)


def _projection(connection: Any, root: Path, normalization_sha: str) -> tuple[dict[str, Any], Any, PublishedSilverDataset]:
    receipt = replay_original_income(connection, root, normalization_sha)
    layout = _layout(root)
    bronze = load_bronze_result(layout.root, ManifestRef.model_validate(receipt["bronze_reference"]))
    ref = ManifestRef.model_validate(receipt["silver_reference"])
    path = resolve_silver_reference(layout, ref)
    loaded = load_manifest(path, expected_sha256=ref.sha256, verify_files=True)
    manifest = loaded.manifest
    # These counts come from replay, not user-supplied arguments. The closed
    # original-income epoch supplies three dictionary-backed facts per report.
    if (len(bronze.result.rows) != 2 or receipt["native_statement_count"] != 2
        or receipt["canonical_fact_count"] != 6 or manifest.row_count != 6
        or len(manifest.files) != 1 or manifest.dataset is not DatasetName.FUNDAMENTAL_PIT
        or manifest.run_ids != (bronze.result.request_id,)):
        raise ValueError("financial source-to-fact projection differs from reviewed count semantics")
    published = PublishedSilverDataset(version_directory=path.parent,
        parquet_path=path.parent / manifest.files[0].path, manifest_path=path,
        manifest=manifest, manifest_sha256=ref.sha256, created=False)
    return receipt, bronze, published


def _register(
    state: StateConnection, root: Path, published: PublishedSilverDataset,
    bronze: Any, ended: datetime,
) -> None:
    _register_reference_dataset(state, published, data_root=_layout(root).root,
        primary_run_id=bronze.result.request_id, ended_at=ended,
        received_rows=len(bronze.result.rows), accepted_rows=len(bronze.result.rows), rejected_rows=0,
        primary_source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
        last_successful_event_date=published.manifest.max_date,
        projected_native_rows=len(bronze.result.rows))


def _receipt(normalization: dict[str, Any], bronze: Any, registered_at: datetime) -> dict[str, Any]:
    return {"format": "cninfo.original-income-registration.v1", "registration_policy": POLICY,
        "normalization_reference": normalization["reference"], "capture_sha256": normalization["capture_sha256"],
        "bronze_reference": normalization["bronze_reference"], "silver_reference": normalization["silver_reference"],
        "dictionary_reference": normalization["dictionary_reference"], "source_run_id": bronze.result.request_id,
        "source_schema_fingerprint": bronze.source_lineage.source_schema_fingerprint,
        "source_observed_at": bronze.result.observed_at.isoformat(),
        "normalization_ingested_at": normalization["normalized_at"], "registered_at": registered_at.astimezone(UTC).isoformat(),
        "native_received_rows": len(bronze.result.rows), "native_accepted_rows": len(bronze.result.rows),
        "canonical_fact_rows": normalization["canonical_fact_count"],
        "normalization_code_version": normalization["code_version"], "config_sha256": normalization["config_sha256"],
        "operationally_registered": True, "source_acceptance_complete": False,
        "correction_population_attested": False, "p3_complete": False,
        "actionable": False, "execution_authorized": False}


def register_original_income(connection: Any, root: Path, normalization_sha: str) -> dict[str, Any]:
    """Replay the exact projection, register native counts and publish its binding."""
    normalization, bronze, published = _projection(connection, root, normalization_sha)
    layout = _layout(root)
    state = connect_state_database(layout.state_db)
    try:
        initialize_state_database(state)
        start_provider_run(state, ProviderRunStart(run_id=bronze.result.request_id, provider="cninfo",
            dataset=DatasetName.FUNDAMENTAL_PIT, request_hash=bronze.result.request_fingerprint,
            started_at=bronze.result.observed_at, code_commit=published.manifest.code_commit,
            config_hash=published.manifest.config_hash, expected_rows=len(bronze.result.rows)))
        run = _provider_run(state, bronze.result.request_id)
        ended = datetime.fromisoformat(str(run["ended_at"])) if run["status"] == "SUCCESS" else datetime.now(UTC)
        _register(state, root, published, bronze, ended)
    finally:
        state.close()
    receipt = _receipt(normalization, bronze, ended)
    raw = canonical_bytes(receipt)
    ref = _reference(hashlib.sha256(raw).hexdigest())
    publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw)
    # Check the committed SQL version/counts as well as the exact immutable
    # registration bytes before returning success. No existing watermark moves
    # backward when an older completed registration is replayed.
    return replay_income_registration(connection, root, ref.sha256)


def replay_income_registration(connection: Any, root: Path, registration_sha: str) -> dict[str, Any]:
    """Verify exact source/projection/SQL evidence using read-only state access."""
    layout = _layout(root)
    ref = _reference(registration_sha)
    _, raw = read_regular_file_without_symlinks(layout.root / ref.path)
    receipt = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != ref.sha256 or canonical_bytes(receipt) != raw:
        raise ValueError("financial registration manifest changed")
    norm_ref = ManifestRef.model_validate(receipt["normalization_reference"])
    normalization, bronze, published = _projection(connection, root, norm_ref.sha256)
    if norm_ref.model_dump(mode="json") != normalization["reference"]:
        raise ValueError("financial registration normalization identity differs")
    registered = datetime.fromisoformat(receipt["registered_at"])
    if registered.tzinfo is None or registered.utcoffset() is None or registered > datetime.now(UTC):
        raise ValueError("financial registration clock must be observed")
    if canonical_bytes(_receipt(normalization, bronze, registered)) != raw:
        raise ValueError("financial registration counts, lineage or authority differ from exact source replay")
    state = connect_state_database(layout.state_db, read_only=True)
    try:
        initialize_state_database(state)
        run = _provider_run(state, bronze.result.request_id)
        if run["status"] != "SUCCESS":
            raise ValueError("financial registration source run is not complete")
        _register(state, root, published, bronze, registered)
    finally:
        state.close()
    return {**receipt, "reference": ref.model_dump(mode="json")}
