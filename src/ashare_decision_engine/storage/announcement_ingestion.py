"""Admit matched official disclosure metadata; downloaded bodies are not retained."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.providers.cninfo import SOURCE_PROFILE, capture, normalize
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.announcements import publish_announcement_metadata_history
from ashare_decision_engine.storage.catalog import connect_state_database, initialize_state_database
from ashare_decision_engine.storage.csmar_contract import _folder, _write
from ashare_decision_engine.storage.csmar_trading_sources import _probe
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.registry import (
    ProviderRunStart,
    register_published_dataset,
    start_provider_run,
)
from ashare_decision_engine.storage.silver import SilverWriteContext


def ingest_matched_announcements(root: Path, csmar_probe_sha: str) -> dict[str, Any]:
    """One fixed official query and at most 30 public PDFs, no paid API request."""
    probe, original_clock = _probe(root, csmar_probe_sha)
    request = probe["request"]
    fields = ["AnnouncementID", "DeclareDate", "FullDeclareDate", "Title", "Symbol", "SecurityTypeID", "SecurityType"]
    import re
    matched = re.fullmatch(r"Symbol='((?:00|30)\d{4})'", request.get("condition", ""))
    rows = probe["response"].get("previewDatas")
    if (request.get("table") != "ANN_Security" or request.get("columns") != fields or matched is None
        or type(probe["count"]) is not int or not 1 <= probe["count"] <= 30
        or not isinstance(rows, list) or len(rows) != probe["count"]
        or any(not isinstance(row, dict) or set(row) != set(fields)
               or row["SecurityTypeID"] != "P50100" or row["SecurityType"] != "A股" for row in rows)):
        raise ValueError("CSMAR announcement projection/count differs")
    start, end, symbol = date.fromisoformat(request["startTime"]), date.fromisoformat(request["endTime"]), matched[1]+".SZ"
    official, documents = capture(symbol, start, end)
    if datetime.fromisoformat(official["capture_completed_at"]) < original_clock:
        raise ValueError("official capture predates its CSMAR cross-check")
    hashes = {key: {"sha256": hashlib.sha256(body).hexdigest(), "size_bytes": len(body)} for key, body in documents.items()}
    source = {"profile": SOURCE_PROFILE, "csmar_probe_sha256": csmar_probe_sha,
              "official_capture": official, "documents": hashes, "body_retained": False}
    raw = canonical_json_bytes(source)
    digest = hashlib.sha256(raw).hexdigest()
    run_id = f"cninfo-{digest}"
    records = normalize(official, documents, probe["response"]["previewDatas"], symbol=symbol,
                         start=start, end=end, run_id=run_id)
    # Only source metadata/hashes survive beyond this boundary.
    documents.clear()
    _write(_folder(root), f"announcement-source-{digest}.json", raw)
    settings = load_settings(root/"configs/default.yaml")
    layout = LakeLayout.from_settings(settings, repo_root=root)
    schema = hashlib.sha256(canonical_json_bytes({"profile": SOURCE_PROFILE, "fields": fields,
                                                 "document_hash_basis": "retrieved_authoritative_document_bytes"})).hexdigest()
    code = "working-tree."+hashlib.sha256(b"".join(p.read_bytes() for p in sorted((root/"src").rglob("*.py")))).hexdigest()
    config_hash = settings_sha256(settings)
    connection = connect_state_database(layout.state_db)
    try:
        initialize_state_database(connection)
        start_provider_run(connection, ProviderRunStart(run_id=run_id, provider="cninfo", dataset=DatasetName.ANNOUNCEMENT,
            request_hash=digest, started_at=datetime.fromisoformat(official["capture_started_at"]),
            code_commit=code, config_hash=config_hash, expected_rows=len(records)))
        published = publish_announcement_metadata_history(layout=layout, records=records,
            context=SilverWriteContext(run_ids=(run_id,), providers=("cninfo",), request_fingerprints=(digest,),
                source_schema_fingerprints=(schema,), code_commit=code, config_hash=config_hash, created_at=datetime.now(UTC)))
        register_published_dataset(connection, published, data_root=layout.root, primary_run_id=run_id,
            ended_at=datetime.now(UTC), received_rows=len(records), accepted_rows=len(records), rejected_rows=0,
            primary_source_schema_fingerprint=schema, last_successful_event_date=max(row.published_at.astimezone(ZoneInfo("Asia/Shanghai")).date() for row in records))
    finally:
        connection.close()
    reference = ManifestRef(path=published.manifest_path.relative_to(layout.silver).as_posix(), sha256=published.manifest_sha256)
    receipt = {"format": "official-announcement-ingestion.v1", "status": "BOUNDED_P3_ANNOUNCEMENTS_PUBLISHED",
               "source_sha256": digest, "source_probe_sha256": csmar_probe_sha,
               "reference": reference.model_dump(mode="json"), "row_count": len(records),
               "scope": {"symbol": symbol, "start": str(start), "end": str(end)},
               "document_hashes": hashes, "body_retained": False, "historical_pit_authorized": False,
               "p3_complete": False, "actionable": False, "execution_authorized": False}
    _write(_folder(root), f"announcement-receipt-{digest}.json", canonical_json_bytes(receipt))
    return receipt
