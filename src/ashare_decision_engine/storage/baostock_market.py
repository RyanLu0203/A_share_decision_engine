"""PostgreSQL source preservation and independent immutable public-bar roots.

These roots are explicit candidate inputs. No operational watermark, existing
CSMAR root, security-master authority or complete P3 snapshot is changed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pyarrow as pa

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.normalizers.baostock_observed import (
    NORMALIZER,
    normalize_observed_bars,
)
from ashare_decision_engine.data.providers.baostock_observed import (
    PROFILE,
    capture_rows,
    observed_result,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.quality import QualityIssue, QualityReport, QualitySeverity
from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.cninfo_cash_actions import _layout
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionSnapshotSource,
    inspect_decision_input_source,
)
from ashare_decision_engine.storage.market import (
    DAILY_BAR_SPEC,
    MarketRecord,
    canonical_market_table_content_hash,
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
from ashare_decision_engine.storage.reference import load_trading_calendar

DDL = """
CREATE TABLE IF NOT EXISTS csmar.public_market_snapshot_evidence (
    input_sha256 text PRIMARY KEY CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    bundle_sha256 text UNIQUE NOT NULL CHECK (bundle_sha256 ~ '^[0-9a-f]{64}$'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 4194304),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def _reference(digest: str) -> ManifestRef:
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid public-bar normalization digest")
    return ManifestRef(
        path=f"_metadata/public-bar-normalizations/provider=baostock/normalization_sha256={digest}/manifest.json",
        sha256=digest,
    )


def _read_json(path: Path, digest: str, maximum: int = 4_194_304) -> dict[str, Any]:
    _reference(digest)
    raw = _read(path, maximum)
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or hashlib.sha256(raw).hexdigest() != digest
        or canonical_bytes(value) != raw
    ):
        raise ValueError("public market evidence bytes changed")
    return value


def _input_identity(capture_sha: str, calendar_ref: ManifestRef, config: str) -> str:
    inputs = {
        "profile": PROFILE,
        "normalizer": NORMALIZER,
        "capture_sha256": capture_sha,
        "calendar_reference": calendar_ref.model_dump(mode="json"),
        "config_sha256": config,
    }
    return hashlib.sha256(canonical_bytes(inputs)).hexdigest()


def _parents(
    root: Path, capture_sha: str, calendar_ref: ManifestRef
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _reference(capture_sha)
    capture = _read_json(
        _folder(root) / f"public-market-source-candidates-{capture_sha}.json", capture_sha
    )
    capture_rows(capture)
    layout = _layout(root)
    inspect_decision_input_source(
        layout=layout,
        source=DecisionSnapshotSource(DatasetName.TRADING_CALENDAR, calendar_ref),
        decision_time=datetime.now(UTC),
    )
    records = load_trading_calendar(
        layout.silver / calendar_ref.path, expected_manifest_sha256=calendar_ref.sha256
    )
    return capture, [r.model_dump(mode="json") for r in records]


def _quality(rows: int) -> QualityReport:
    return QualityReport(
        dataset=DatasetName.DAILY_BAR,
        row_count=rows,
        issues=(
            QualityIssue(
                code="OBSERVED_PUBLIC_QUOTE_CANDIDATE",
                severity=QualitySeverity.WARNING,
                message="Bounded official-session quotes; full source acceptance, universe, factor policy and risk history remain open.",
            ),
        ),
    )


def _table(bundle: dict[str, Any]) -> tuple[Any, pa.Table]:
    result = observed_result(bundle)
    normalized = normalize_observed_bars(result)
    table = market_records_to_arrow_table(
        cast(tuple[MarketRecord, ...], normalized.records), spec=DAILY_BAR_SPEC
    )
    return result, table


def _report(bundle: dict[str, Any], table: pa.Table) -> bytes:
    monthly = Counter(day.strftime("%Y-%m") for day in table.column("trade_date").to_pylist())
    lines = [
        "# 公开来源未复权行情标准化",
        "",
        f"已将 {table.num_rows} 条真实未复权日行情发布为独立、可回放的候选数据根。",
        "范围为 000001.SZ;完整 17 字段原始查询、SDK 页证据和官方日历均保留。",
        "",
        f"完整来源包观察时间(UTC):{bundle['observed_at']}",
        f"标准化时间(UTC):{bundle['normalized_at']}",
        "",
        "| 月份 | 实际行情条数 |",
        "|---|---:|",
    ]
    lines += [f"| {month} | {count} |" for month, count in sorted(monthly.items())]
    lines += [
        "",
        "源 open/high/low/close 保持未复权;volume 以股、amount 以人民币元保存。",
        "pre_close 保留来源交易参考价;除息日不将它当作上一交易日真实收盘价计算收益。",
        "二元 isST、当前身份及因子事件只保留为来源证据,没有生成风险状态、历史成员或复权收益。",
        "本次创建独立的 P2 不可变候选根,未改动既有 CSMAR 根或任何运行水位。",
        "完整来源验收、证券主数据、独立预期证券范围、十一项 P3 与每日决策及决策复盘仍未完成。",
        "",
    ]
    return "\n".join(lines).encode()


def _receipt(
    bundle: dict[str, Any],
    input_sha: str,
    bundle_sha: str,
    bronze: ManifestRef,
    batch: ManifestRef,
    commit: ManifestRef,
    table: pa.Table,
) -> dict[str, Any]:
    if input_sha != _input_identity(
        bundle["source_capture_sha256"],
        ManifestRef.model_validate(bundle["calendar_reference"]),
        bundle["config_sha256"],
    ):
        raise ValueError("public-bar input identity differs from its exact parents")
    report = _report(bundle, table)
    report_sha = hashlib.sha256(report).hexdigest()
    return {
        "format": "baostock.observed-public-bars-normalization.v1",
        "profile": PROFILE,
        "normalizer": NORMALIZER,
        "input_sha256": input_sha,
        "bundle_sha256": bundle_sha,
        "capture_sha256": bundle["source_capture_sha256"],
        "calendar_reference": bundle["calendar_reference"],
        "bronze_reference": bronze.model_dump(mode="json"),
        "batch_reference": batch.model_dump(mode="json"),
        "market_reference": commit.model_dump(mode="json"),
        "native_quote_rows": table.num_rows,
        "canonical_bar_rows": table.num_rows,
        "supporting_query_counts": {
            q["kind"]: q["row_count"]
            for q in bundle["source_capture"]["queries"]
            if q["kind"] != "daily"
        },
        "observed_at": bundle["observed_at"],
        "normalized_at": bundle["normalized_at"],
        "created_at": bundle["created_at"],
        "code_version": bundle["code_version"],
        "config_sha256": bundle["config_sha256"],
        "content_sha256": canonical_market_table_content_hash(table, spec=DAILY_BAR_SPEC),
        "report_reference": {
            "path": f"reports/observed-public-bars/report_sha256={report_sha}/report.md",
            "sha256": report_sha,
        },
        "canonical_published": True,
        "operationally_registered": False,
        "default_watermark_changed": False,
        "source_acceptance_complete": False,
        "p3_complete": False,
        "actionable": False,
        "execution_authorized": False,
    }


def publish_observed_bars(
    connection: Any, root: Path, capture_sha: str, calendar_ref: ManifestRef
) -> dict[str, Any]:
    """Publish one independent dataset root; repeat calls replay first clocks."""
    layout = _layout(root)
    config = settings_sha256(load_settings(root / "configs/default.yaml"))
    input_sha = _input_identity(capture_sha, calendar_ref, config)
    pointer = _folder(root) / f"observed-public-bars-{input_sha}.json"
    if pointer.exists():
        raw = _read(pointer, 4096)
        ref = ManifestRef.model_validate_json(raw)
        if canonical_bytes(ref.model_dump(mode="json")) != raw:
            raise ValueError("public-bar publication pointer changed")
        receipt = replay_observed_bars(connection, root, ref.sha256)
        if receipt["input_sha256"] != input_sha:
            raise ValueError("public-bar publication input differs")
        return receipt
    capture, calendar = _parents(root, capture_sha, calendar_ref)
    bundle: dict[str, Any] = {
        "profile": PROFILE,
        "source_capture": capture,
        "source_capture_sha256": capture_sha,
        "calendar_reference": calendar_ref.model_dump(mode="json"),
        "calendar_records": calendar,
        "observed_at": datetime.now(UTC).isoformat(),
        "normalized_at": datetime.now(UTC).isoformat(),
        "created_at": datetime.now(UTC).isoformat(),
        "config_sha256": config,
        "code_version": "working-tree."
        + hashlib.sha256(
            b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py")))
        ).hexdigest(),
    }
    _table(bundle)  # All schema/value/calendar checks precede durable writes.
    raw = canonical_bytes(bundle)
    digest = hashlib.sha256(raw).hexdigest()
    with connection.transaction():
        connection.execute(DDL)
        connection.execute(
            "INSERT INTO csmar.public_market_snapshot_evidence (input_sha256,bundle_sha256,source_bytes,observed_at) VALUES (%s,%s,%s,%s) ON CONFLICT (input_sha256) DO NOTHING",
            (input_sha, digest, raw, datetime.fromisoformat(bundle["observed_at"])),
        )
        row = connection.execute(
            "SELECT bundle_sha256,source_bytes,observed_at FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
            (input_sha,),
        ).fetchone()
        if row is None:
            raise ValueError("public-market source capture missing")
        raw, digest = bytes(row[1]), str(row[0])
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("public-market SQL source bytes changed")
        bundle = json.loads(raw)
        if (
            bundle["source_capture"] != capture
            or bundle["calendar_records"] != calendar
            or bundle["calendar_reference"] != calendar_ref.model_dump(mode="json")
            or bundle["source_capture_sha256"] != capture_sha
            or bundle["config_sha256"] != config
            or row[2] != datetime.fromisoformat(bundle["observed_at"])
        ):
            raise ValueError("public-market persisted source closure differs")
    _write(_folder(root), f"public-market-bundle-{digest}.json", raw)
    result, table = _table(bundle)
    bronze = publish_bronze_result(layout=layout, result=result)
    days = table.column("trade_date").to_pylist()
    partitions = tuple(
        sorted(
            {PartitionKey(year=d.year, month=d.month) for d in days},
            key=lambda p: (p.year, p.month),
        )
    )
    created = datetime.fromisoformat(bundle["created_at"])
    quality = _quality(table.num_rows)
    batch = publish_market_batch(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        table=table,
        quality_report=quality,
        context=MarketBatchWriteContext(
            normalizer_version=NORMALIZER,
            created_at=created,
            source_runs=(bronze.source_lineage,),
            primary_run_id=result.request_id,
            parent_dataset_version=None,
            scope=BatchScope(
                start_date=result.request.start_date,
                end_date=result.request.end_date,
                symbols=("000001.SZ",),
                full_expected_universe=False,
                expected_universe_snapshot=None,
                affected_partitions=partitions,
            ),
            daily_completeness=None,
            expected_rows=table.num_rows,
            code_commit=bundle["code_version"],
            config_hash=config,
        ),
    )
    commit = materialize_market_batch_commit(
        layout=layout,
        spec=DAILY_BAR_SPEC,
        batch=batch,
        accepted_table=table,
        operation=DatasetOperation.APPEND,
        partition_quality_reports={
            p: _quality(sum(p.contains(d) for d in days)) for p in partitions
        },
        commit_quality_report=quality,
        partition_created_at=created,
        commit_created_at=created,
    ).commit
    receipt = _receipt(
        bundle, input_sha, digest, bronze.reference, batch.reference, commit.ref, table
    )
    report_ref = receipt["report_reference"]
    publish_immutable_bytes(
        root=layout.root, target=layout.root / report_ref["path"], payload=_report(bundle, table)
    )
    raw_receipt = canonical_bytes(receipt)
    ref = _reference(hashlib.sha256(raw_receipt).hexdigest())
    publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw_receipt)
    _write(_folder(root), pointer.name, canonical_bytes(ref.model_dump(mode="json")))
    return replay_observed_bars(connection, root, ref.sha256)


def replay_observed_bars(connection: Any, root: Path, normalization_sha: str) -> dict[str, Any]:
    """Read-only exact SQL/native/calendar/Bronze/Parquet/report replay."""
    layout = _layout(root)
    ref = _reference(normalization_sha)
    receipt = _read_json(layout.root / ref.path, ref.sha256, 131_072)
    digest, input_sha = receipt["bundle_sha256"], receipt["input_sha256"]
    bundle = _read_json(_folder(root) / f"public-market-bundle-{digest}.json", digest)
    row = connection.execute(
        "SELECT bundle_sha256,source_bytes,observed_at FROM csmar.public_market_snapshot_evidence WHERE input_sha256=%s",
        (input_sha,),
    ).fetchone()
    if (
        row is None
        or str(row[0]) != digest
        or bytes(row[1]) != canonical_bytes(bundle)
        or row[2] != datetime.fromisoformat(bundle["observed_at"])
    ):
        raise ValueError("public-market PostgreSQL source missing/changed")
    capture, calendar = _parents(
        root,
        bundle["source_capture_sha256"],
        ManifestRef.model_validate(bundle["calendar_reference"]),
    )
    if capture != bundle["source_capture"] or calendar != bundle["calendar_records"]:
        raise ValueError("public-market source/calendar parent differs")
    result, table = _table(bundle)
    bronze_ref = ManifestRef.model_validate(receipt["bronze_reference"])
    bronze = load_bronze_result(layout.root, bronze_ref)
    if bronze.result != result:
        raise ValueError("public-market Bronze result differs")
    commit_ref = ManifestRef.model_validate(receipt["market_reference"])
    replayed = verify_market_dataset_replay(layout.root, commit_ref, spec=DAILY_BAR_SPEC)
    head = replayed.history.generations[0].commit.manifest
    if not isinstance(head, DatasetCommitManifest):
        raise ValueError("public-market dataset root manifest differs")
    batch_ref = ManifestRef.model_validate(receipt["batch_reference"])
    if (
        len(replayed.history.generations) != 1
        or head.normalizer_version != NORMALIZER
        or head.trigger_batches != (batch_ref,)
        or len(replayed.bronze_results) != 1
        or replayed.bronze_results[0].result != result
    ):
        raise ValueError("public-market independent root lineage differs")
    materialized = pa.concat_tables([p.table for p in replayed.partitions])
    if materialized.num_rows != table.num_rows or canonical_market_table_content_hash(
        materialized, spec=DAILY_BAR_SPEC
    ) != canonical_market_table_content_hash(table, spec=DAILY_BAR_SPEC):
        raise ValueError("public-market stored canonical rows differ")
    expected = _receipt(bundle, input_sha, digest, bronze_ref, batch_ref, commit_ref, table)
    if receipt != expected:
        raise ValueError("public-bar normalization receipt changed")
    report_ref = receipt["report_reference"]
    if _read(layout.root / report_ref["path"], 131_072) != _report(bundle, table):
        raise ValueError("public-bar report bytes changed")
    return {
        **receipt,
        "reference": ref.model_dump(mode="json"),
        "report_path": str(layout.root / report_ref["path"]),
    }
