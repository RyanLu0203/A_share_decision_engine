"""Source-preserving SQL and Parquet replay of observed daily risk labels.

These research observations are not a security master or continuous legal-risk
history. Filled dates stay excluded and missing sessions remain explicit.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any

from ashare_decision_engine.data.providers.csmar import _object
from ashare_decision_engine.data.providers.csmar_risk_status import (
    RiskStatusCoverage,
    replay_risk_status_captures,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_silver_reference,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import load_trading_calendar

FORMAT = "csmar.daily-risk-status-source.v1"
DDL = """
CREATE TABLE IF NOT EXISTS csmar.risk_status_source_evidence (
    source_sha256 text PRIMARY KEY CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 4194304),
    stored_at timestamptz NOT NULL DEFAULT now()
);
"""


def _coverage(layout: LakeLayout, payload: dict[str, Any]) -> RiskStatusCoverage:
    if set(payload) != {"format", "symbol", "start_date", "end_date", "decision_time", "calendar_reference", "captures"} or payload["format"] != FORMAT:
        raise ValueError("risk-status source closure shape differs")
    if type(payload["captures"]) is not list or not 1 <= len(payload["captures"]) <= 512:
        raise ValueError("risk-status capture budget exceeded")
    if len(canonical_bytes(payload)) > 4_194_304:
        raise ValueError("risk-status source byte budget exceeded")
    cutoff = datetime.fromisoformat(payload["decision_time"])
    if cutoff.utcoffset() is None or cutoff > datetime.now(UTC):
        raise ValueError("risk-status cutoff must be observed and timezone-aware")
    ref = ManifestRef.model_validate(payload["calendar_reference"])
    calendar = load_trading_calendar(resolve_silver_reference(layout, ref), expected_manifest_sha256=ref.sha256)
    suffix = payload["symbol"].rsplit(".", 1)[-1]
    exchange = {"SZ": Exchange.SZSE, "SH": Exchange.SSE, "BJ": Exchange.BSE}.get(suffix)
    if exchange is None:
        raise ValueError("risk-status exchange is invalid")
    selected = [row for row in calendar if row.exchange is exchange]
    if any(not row.pit.is_available_by(cutoff) for row in selected):
        raise ValueError("risk-status calendar was unavailable at the source cutoff")
    return replay_risk_status_captures(payload["captures"], symbol=payload["symbol"],
        start_date=date.fromisoformat(payload["start_date"]), end_date=date.fromisoformat(payload["end_date"]),
        sessions={row.session_date: row.is_open for row in selected}, decision_time=cutoff)


def _artifacts(payload: dict[str, Any], coverage: RiskStatusCoverage) -> tuple[bytes, bytes, bytes]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    schema = pa.schema([("symbol", pa.string()), ("session_date", pa.date32()),
        ("risk_warning_status", pa.string()), ("available_at", pa.timestamp("us", tz="UTC"))])
    table = pa.Table.from_pylist([asdict(row) for row in coverage.observations], schema=schema)
    output = io.BytesIO()
    pq.write_table(table, output, compression="zstd")
    parquet = output.getvalue()
    receipt = {"format": "csmar.daily-risk-status-observation-publication.v1",
        "source_sha256": hashlib.sha256(canonical_bytes(payload)).hexdigest(),
        "calendar_reference": payload["calendar_reference"], "decision_time": payload["decision_time"],
        "symbol": coverage.symbol, "start_date": str(coverage.start_date), "end_date": str(coverage.end_date),
        "native_rows": sum(len(capture["calls"][1]["data"]["previewDatas"]) for capture in payload["captures"]),
        "observed_session_rows": len(coverage.observations), "excluded_filled_dates": [str(day) for day in coverage.excluded_filled_dates],
        "missing_session_dates": [str(day) for day in coverage.missing_session_dates],
        "complete_session_observations": coverage.session_coverage_complete,
        "parquet_sha256": hashlib.sha256(parquet).hexdigest(),
        "security_master_published": False, "continuous_risk_history_attested": False,
        "source_acceptance_complete": False, "expected_universe_published": False,
        "p9_decision_produced": False, "execution_authorized": False}
    markdown = (f"# 交易日风险状态观测核验\n\n证券:{coverage.symbol};范围:{coverage.start_date} 至 {coverage.end_date}。\n\n"
        f"原始行 {receipt['native_rows']} 条;明确交易日观测 {len(coverage.observations)} 条;"
        f"排除填充日期 {len(coverage.excluded_filled_dates)} 个;缺失交易日 {len(coverage.missing_session_dates)} 个。\n\n"
        "每条记录保留真实查询完成时间作为可得性上界,不能回填历史可得性。\n\n"
        "这是离散交易日观测,不证明连续法律风险区间、完整证券主表或独立股票范围;尚未产生每日决策或盘后决策复盘。\n").encode()
    return parquet, canonical_bytes(receipt), markdown


def _response(layout: LakeLayout, digest: str, receipt: bytes) -> dict[str, Any]:
    folder = layout.reports / "security-status-observations" / f"source_sha256={digest}"
    return {**json.loads(receipt), "reference": {"path": (folder / "manifest.json").relative_to(layout.root).as_posix(),
        "sha256": hashlib.sha256(receipt).hexdigest()}, "report_path": str(folder / "report.md")}


def publish_risk_status_observations(connection: Any, layout: LakeLayout, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist exact native evidence before publishing deterministic research files.

    A filesystem failure leaves recoverable SQL evidence. The manifest is written
    last; no registry, dataset head, watermark or decision journal is advanced.
    """
    coverage = _coverage(layout, payload)
    raw = canonical_bytes(payload)
    digest = hashlib.sha256(raw).hexdigest()
    parquet, receipt, markdown = _artifacts(payload, coverage)
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.risk_status_source_evidence(source_sha256,source_bytes) VALUES (%s,%s) ON CONFLICT DO NOTHING", (digest, raw))
        saved = connection.execute("SELECT source_bytes FROM csmar.risk_status_source_evidence WHERE source_sha256=%s", (digest,)).fetchone()
        if saved is None or bytes(saved[0]) != raw:
            raise ValueError("risk-status SQL source differs")
    folder = layout.reports / "security-status-observations" / f"source_sha256={digest}"
    for name, content in [("observations.parquet", parquet), ("report.md", markdown), ("manifest.json", receipt)]:
        publish_immutable_bytes(root=layout.root, target=folder / name, payload=content)
    return replay_risk_status_observations(connection, layout, digest)


def replay_risk_status_observations(connection: Any, layout: LakeLayout, digest: str) -> dict[str, Any]:
    """Require SQL, calendar, source replay and all immutable file bytes to agree."""
    require_sha256(digest, field_name="risk-status source checksum")
    saved = connection.execute("SELECT source_bytes FROM csmar.risk_status_source_evidence WHERE source_sha256=%s", (digest,)).fetchone()
    if saved is None:
        raise ValueError("risk-status SQL source is missing")
    raw = bytes(saved[0])
    if len(raw) > 4_194_304 or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("risk-status SQL source checksum differs")
    payload = json.loads(raw, object_pairs_hook=_object)
    if type(payload) is not dict or canonical_bytes(payload) != raw:
        raise ValueError("risk-status SQL source is not canonical")
    parquet, receipt, markdown = _artifacts(payload, _coverage(layout, payload))
    folder = layout.reports / "security-status-observations" / f"source_sha256={digest}"
    for name, expected in [("observations.parquet", parquet), ("report.md", markdown), ("manifest.json", receipt)]:
        _, observed = read_regular_file_without_symlinks(folder / name)
        if observed != expected:
            raise ValueError("risk-status research artifact differs from source replay")
    return _response(layout, digest, receipt)
