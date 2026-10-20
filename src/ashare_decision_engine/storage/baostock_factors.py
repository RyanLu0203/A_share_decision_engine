"""PostgreSQL source preservation and independent immutable public-factor roots.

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
from ashare_decision_engine.data.normalizers.baostock_factors import (
    NORMALIZER,
    normalize_back_factors,
)
from ashare_decision_engine.data.providers.baostock_factors import PROFILE, factor_result
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.quality import QualityIssue, QualityReport, QualitySeverity
from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes
from ashare_decision_engine.storage.baostock_market import (
    DDL,
    _read_json,
    replay_observed_bars,
)
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.cninfo_cash_actions import _layout
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.market import (
    ADJUSTMENT_FACTOR_SPEC,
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


def _reference(digest: str) -> ManifestRef:
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid public-factor normalization digest")
    return ManifestRef(
        path=f"_metadata/public-factor-normalizations/provider=baostock/normalization_sha256={digest}/manifest.json",
        sha256=digest,
    )


def _input_identity(bar_sha: str, verification_sha: str, documents_sha: str, config: str) -> str:
    return hashlib.sha256(
        canonical_bytes(
            {
                "profile": PROFILE,
                "normalizer": NORMALIZER,
                "bar_sha256": bar_sha,
                "verification_sha256": verification_sha,
                "documents_sha256": documents_sha,
                "config_sha256": config,
            }
        )
    ).hexdigest()


def _parents(
    connection: Any, root: Path, bar_sha: str, verification_sha: str, documents_sha: str
) -> dict[str, Any]:
    for digest in (bar_sha, verification_sha, documents_sha):
        _reference(digest)
    layout = _layout(root)
    bar = replay_observed_bars(connection, root, bar_sha)
    bar_ref = ManifestRef.model_validate(bar["reference"])
    manifest = _read_json(layout.root / bar_ref.path, bar_sha, 131_072)
    quote = _read_json(
        _folder(root) / f"public-market-bundle-{bar['bundle_sha256']}.json", bar["bundle_sha256"]
    )
    verification = _read_json(
        _folder(root) / f"public-adjusted-price-method-{verification_sha}.json", verification_sha
    )
    documents = _read_json(
        _folder(root) / f"public-market-method-documents-{documents_sha}.json",
        documents_sha,
        131_072,
    )
    if not isinstance(documents.get("documents"), list) or len(documents["documents"]) != 3:
        raise ValueError("public-factor documentation closure differs")
    texts = {}
    for item in documents["documents"]:
        digest = item["sha256"]
        _reference(digest)
        texts[item["name"]] = _read(
            _folder(root) / f"baostock-official-method-{digest}.md", 131_072
        ).decode()
    return {
        "quote_bundle": quote,
        "bar_manifest": manifest,
        "bar_reference": bar_ref.model_dump(mode="json"),
        "verification_capture": verification,
        "verification_sha256": verification_sha,
        "documentation": {"manifest": documents, "sha256": documents_sha, "texts": texts},
    }


def _quality(rows: int) -> QualityReport:
    return QualityReport(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        row_count=rows,
        issues=(
            QualityIssue(
                code="OBSERVED_PUBLIC_BACK_FACTOR_CANDIDATE",
                severity=QualitySeverity.WARNING,
                message="Actual quote-driven factor intervals; full source acceptance, universe and a distinct provider price-return policy remain open.",
            ),
        ),
    )


def _table(bundle: dict[str, Any]) -> tuple[Any, pa.Table]:
    result = factor_result(bundle)
    normalized = normalize_back_factors(result)
    table = market_records_to_arrow_table(
        cast(tuple[MarketRecord, ...], normalized.records), spec=ADJUSTMENT_FACTOR_SPEC
    )
    return result, table


def _report(bundle: dict[str, Any], table: pa.Table) -> bytes:
    monthly = Counter(day.strftime("%Y-%m") for day in table.column("trade_date").to_pylist())
    native = len(bundle["quote_bundle"]["source_capture"]["queries"][2]["rows"])
    lines = [
        "# 公开来源后复权因子标准化",
        "",
        f"{native} 条原始因子事件按已验证的生效区间映射至 {table.num_rows} 个真实报价日。",
        "完整原始17字段报价、因子事件、两种实测复权报价、三份固定官方文档及独立日历均保留。",
        "原始事件数、报价驱动行数和标准记录数分别计数;不会将逐日映射数写作接口事件数。",
        "",
        f"完整来源包观察时间(UTC):{bundle['observed_at']}",
        f"标准化时间(UTC):{bundle['normalized_at']}",
        "",
        "| 月份 | 标准因子条数 |",
        "|---|---:|",
    ]
    lines += [f"| {month} | {count} |" for month, count in sorted(monthly.items())]
    lines += [
        "",
        "每个实际报价日选择不晚于该日的最近原始事件;没有前置锚点即停止。",
        "前后复权各五项价格必须与原价乘以对应原生因子精确一致,不使用容差、插值或前收替代。",
        "固定官方说明中公式方向与注释的矛盾已显式记录;此版本只使用同源实际报价已证明的乘法及有效区间。",
        "这是提供方的价格复权因子,不是投资者分红总收益、成交价、到账或账户NAV。",
        "没有生成收益特征、日指标、风险状态或历史成员。既有Tushare收益契约保持不变。",
        "本次创建独立P2因子候选根,未改变运行登记、水位、既有CSMAR或公开报价根。",
        "完整来源验收、独立收益策略、证券主数据、预期证券范围、十一项P3及每日决策和决策复盘仍未完成。",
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
        bundle["bar_reference"]["sha256"],
        bundle["verification_sha256"],
        bundle["documentation"]["sha256"],
        bundle["config_sha256"],
    ):
        raise ValueError("public-factor input identity differs from its exact parents")
    report = _report(bundle, table)
    report_sha = hashlib.sha256(report).hexdigest()
    return {
        "format": "baostock.observed-public-factors-normalization.v1",
        "profile": PROFILE,
        "normalizer": NORMALIZER,
        "input_sha256": input_sha,
        "bundle_sha256": bundle_sha,
        "bar_reference": bundle["bar_reference"],
        "verification_sha256": bundle["verification_sha256"],
        "documents_sha256": bundle["documentation"]["sha256"],
        "bronze_reference": bronze.model_dump(mode="json"),
        "batch_reference": batch.model_dump(mode="json"),
        "market_reference": commit.model_dump(mode="json"),
        "native_quote_driver_rows": table.num_rows,
        "native_factor_event_rows": len(
            bundle["quote_bundle"]["source_capture"]["queries"][2]["rows"]
        ),
        "native_adjusted_verification_rows": sum(
            q["row_count"] for q in bundle["verification_capture"]["queries"]
        ),
        "exact_price_comparisons": 10 * table.num_rows,
        "canonical_factor_rows": table.num_rows,
        "factor_semantics": "baostock_back_adjusted_price_factor.v1",
        "investor_total_return_attested": False,
        "observed_at": bundle["observed_at"],
        "normalized_at": bundle["normalized_at"],
        "created_at": bundle["created_at"],
        "code_version": bundle["code_version"],
        "config_sha256": bundle["config_sha256"],
        "content_sha256": canonical_market_table_content_hash(table, spec=ADJUSTMENT_FACTOR_SPEC),
        "report_reference": {
            "path": f"reports/observed-public-factors/report_sha256={report_sha}/report.md",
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


def publish_back_factors(
    connection: Any, root: Path, bar_sha: str, verification_sha: str, documents_sha: str
) -> dict[str, Any]:
    """Publish one independent dataset root; repeat calls replay first clocks."""
    layout = _layout(root)
    config = settings_sha256(load_settings(root / "configs/default.yaml"))
    input_sha = _input_identity(bar_sha, verification_sha, documents_sha, config)
    pointer = _folder(root) / f"observed-public-factors-{input_sha}.json"
    if pointer.exists():
        raw = _read(pointer, 4096)
        ref = ManifestRef.model_validate_json(raw)
        if canonical_bytes(ref.model_dump(mode="json")) != raw:
            raise ValueError("public-factor publication pointer changed")
        receipt = replay_back_factors(connection, root, ref.sha256)
        if receipt["input_sha256"] != input_sha:
            raise ValueError("public-factor publication input differs")
        return receipt
    # Close the preflight read transaction before the independent SQL-first
    # capture transaction. Otherwise a later exception can roll back its
    # savepoint together with an implicitly opened parent-read transaction.
    # An explicitly caller-owned outer transaction keeps its normal ownership.
    with connection.transaction():
        parents = _parents(connection, root, bar_sha, verification_sha, documents_sha)
    bundle: dict[str, Any] = {
        "profile": PROFILE,
        **parents,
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
            any(bundle.get(key) != value for key, value in parents.items())
            or bundle["config_sha256"] != config
            or bundle["profile"] != PROFILE
            or row[2] != datetime.fromisoformat(bundle["observed_at"])
        ):
            raise ValueError("public-factor persisted source closure differs")
    _write(_folder(root), f"public-factor-bundle-{digest}.json", raw)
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
        spec=ADJUSTMENT_FACTOR_SPEC,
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
        spec=ADJUSTMENT_FACTOR_SPEC,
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
    return replay_back_factors(connection, root, ref.sha256)


def replay_back_factors(connection: Any, root: Path, normalization_sha: str) -> dict[str, Any]:
    """Read-only exact SQL/native/calendar/Bronze/Parquet/report replay."""
    layout = _layout(root)
    ref = _reference(normalization_sha)
    receipt = _read_json(layout.root / ref.path, ref.sha256, 131_072)
    digest, input_sha = receipt["bundle_sha256"], receipt["input_sha256"]
    bundle = _read_json(_folder(root) / f"public-factor-bundle-{digest}.json", digest)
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
    parents = _parents(
        connection,
        root,
        bundle["bar_reference"]["sha256"],
        bundle["verification_sha256"],
        bundle["documentation"]["sha256"],
    )
    if any(bundle.get(key) != value for key, value in parents.items()):
        raise ValueError("public-factor native/document/calendar parent differs")
    result, table = _table(bundle)
    bronze_ref = ManifestRef.model_validate(receipt["bronze_reference"])
    bronze = load_bronze_result(layout.root, bronze_ref)
    if bronze.result != result:
        raise ValueError("public-market Bronze result differs")
    commit_ref = ManifestRef.model_validate(receipt["market_reference"])
    replayed = verify_market_dataset_replay(layout.root, commit_ref, spec=ADJUSTMENT_FACTOR_SPEC)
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
        materialized, spec=ADJUSTMENT_FACTOR_SPEC
    ) != canonical_market_table_content_hash(table, spec=ADJUSTMENT_FACTOR_SPEC):
        raise ValueError("public-market stored canonical rows differ")
    expected = _receipt(bundle, input_sha, digest, bronze_ref, batch_ref, commit_ref, table)
    if receipt != expected:
        raise ValueError("public-factor normalization receipt changed")
    report_ref = receipt["report_reference"]
    if _read(layout.root / report_ref["path"], 131_072) != _report(bundle, table):
        raise ValueError("public-factor report bytes changed")
    return {
        **receipt,
        "reference": ref.model_dump(mode="json"),
        "report_path": str(layout.root / report_ref["path"]),
    }
