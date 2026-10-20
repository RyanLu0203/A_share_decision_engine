"""Offline admission of exact CSMAR industry evidence into P1/P3 reference roots."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.normalizers.csmar_industry import (
    PROFILE,
    VERSION,
    normalize,
    source_result,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.catalog import connect_state_database, initialize_state_database
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.reference import (
    load_industry_membership_history,
    load_industry_taxonomy,
    publish_industry_membership_history,
    publish_industry_taxonomy,
)
from ashare_decision_engine.storage.registry import (
    ProviderRunStart,
    fail_provider_run,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import SilverWriteContext

DDL = """
CREATE TABLE IF NOT EXISTS csmar.industry_source_capture (
    capture_sha256 text PRIMARY KEY CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'csmar.citic-effective-history.observed.v1'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 4194304),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def load_source(root: Path, digest: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid industry source digest")
    raw = _read(_folder(root)/f"industry-source-{digest}.json", 4_194_304)
    value = json.loads(raw)
    if canonical_bytes(value) != raw or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("industry source identity changed")
    return cast(dict[str, Any], value)


def _capture(connection: Any, payload: dict[str, Any]) -> str:
    raw = canonical_bytes(payload)
    if len(raw) > 4_194_304:
        raise ValueError("industry capture exceeds budget")
    digest = hashlib.sha256(raw).hexdigest()
    observed = datetime.fromisoformat(payload["observed_at"])
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.industry_source_capture (capture_sha256,profile,source_bytes,observed_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (digest, PROFILE, raw, observed))
        row = connection.execute("SELECT source_bytes,observed_at FROM csmar.industry_source_capture WHERE capture_sha256=%s", (digest,)).fetchone()
        if row is None or bytes(row[0]) != raw or row[1] != observed:
            raise ValueError("PostgreSQL industry source replay mismatch")
    return digest


def _record_bytes(records: Any) -> bytes:
    return canonical_bytes(sorted((row.model_dump(mode="json") for row in records), key=canonical_bytes))


def publish_industry(connection: Any, root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    settings = load_settings(root/"configs/default.yaml")
    layout = LakeLayout.from_settings(settings, repo_root=root)
    layout.ensure()
    prepared = {}
    for dataset in (DatasetName.INDUSTRY_TAXONOMY, DatasetName.INDUSTRY_MEMBERSHIP):
        result = source_result(payload, dataset)
        nodes, members = normalize(payload, run_id=result.request_id)
        records = nodes if dataset is DatasetName.INDUSTRY_TAXONOMY else members
        if len(result.rows) != len(records):
            raise ValueError("industry projection/canonical count differs")
        prepared[dataset] = (result, records)
    digest = _capture(connection, payload)
    folder = _folder(root)
    receipt_path = folder/f"p3-industry-{digest}.json"
    if receipt_path.exists():
        raw = _read(receipt_path, 131_072)
        receipt = json.loads(raw)
        if canonical_bytes(receipt) != raw or receipt["capture_sha256"] != digest:
            raise ValueError("industry publication receipt changed")
        for dataset, (result, records) in prepared.items():
            item = receipt["datasets"][dataset.value]
            ref = item["reference"]
            loader = load_industry_taxonomy if dataset is DatasetName.INDUSTRY_TAXONOMY else load_industry_membership_history
            replayed = loader(layout.silver/ref["path"], expected_manifest_sha256=ref["sha256"])
            if _record_bytes(replayed) != _record_bytes(records):
                raise ValueError("industry Silver differs from exact source replay")
            from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
            loaded_bronze = load_bronze_result(layout.root, ManifestRef.model_validate(item["bronze_reference"]))
            if loaded_bronze.result != result:
                raise ValueError("industry Bronze differs from source replay")
        return cast(dict[str, Any], receipt)
    code = "working-tree."+hashlib.sha256(b"".join(p.read_bytes() for p in sorted((root/"src").rglob("*.py")))).hexdigest()
    config = settings_sha256(settings)
    state = connect_state_database(layout.state_db)
    active = None
    active_count = 0
    datasets = {}
    try:
        initialize_state_database(state)
        for dataset, (result, records) in prepared.items():
            bronze = publish_bronze_result(layout=layout, result=result)
            start_provider_run(state, ProviderRunStart(run_id=result.request_id, provider="csmar", dataset=dataset,
                request_hash=result.request_fingerprint, started_at=result.observed_at, code_commit=code,
                config_hash=config, expected_rows=len(records)))
            active, active_count = result.request_id, len(records)
            context = SilverWriteContext(run_ids=(result.request_id,), providers=("csmar",),
                request_fingerprints=(result.request_fingerprint,),
                source_schema_fingerprints=(bronze.source_lineage.source_schema_fingerprint,),
                code_commit=code, config_hash=config, created_at=datetime.now(UTC))
            if dataset is DatasetName.INDUSTRY_TAXONOMY:
                published = publish_industry_taxonomy(layout=layout, nodes=cast(Any, records), context=context)
            else:
                published = publish_industry_membership_history(layout=layout, records=cast(Any, records), context=context)
            register_published_dataset(state, published, data_root=layout.root, primary_run_id=result.request_id,
                ended_at=datetime.now(UTC), received_rows=len(records), accepted_rows=len(records), rejected_rows=0,
                primary_source_schema_fingerprint=bronze.source_lineage.source_schema_fingerprint,
                last_successful_event_date=published.manifest.max_date)
            datasets[dataset.value] = {"reference": {"path": published.manifest_path.relative_to(layout.silver).as_posix(), "sha256": published.manifest_sha256},
                                       "bronze_reference": bronze.reference.model_dump(mode="json"), "row_count": len(records),
                                       "run_id": result.request_id}
            active = None
    except Exception:
        if active is not None:
            fail_provider_run(state, run_id=active, ended_at=datetime.now(UTC), error_category="CSMAR_INDUSTRY_PUBLICATION_FAILED",
                              received_rows=active_count, accepted_rows=0, rejected_rows=active_count)
        raise
    finally:
        state.close()
    receipt = {"format": "csmar.industry-publication.v1", "capture_sha256": digest, "profile": PROFILE,
               "taxonomy": "citic", "taxonomy_version": VERSION, "history_end": payload["history_end"],
               "datasets": datasets, "status": "BOUNDED_REFERENCE_PUBLISHED", "scope_symbols": ["000001.SZ"],
               "publication_basis": payload["publication_basis"], "historical_publication_time_attested": False,
               "full_expected_universe_attested": False, "p3_complete": False, "actionable": False, "execution_authorized": False}
    _write(folder, receipt_path.name, canonical_bytes(receipt))
    return receipt
