"""PostgreSQL source preservation and independent immutable public-indicator roots.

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
from ashare_decision_engine.data.normalizers.baostock_indicators import (
    NORMALIZER,
    normalize_daily_indicators,
)
from ashare_decision_engine.data.providers.baostock_indicators import (
    FIELD_MAP,
    PROFILE,
    UNAVAILABLE_FIELDS,
    indicator_result,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.quality import QualityIssue, QualityReport, QualitySeverity
from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes
from ashare_decision_engine.storage.baostock_factors import replay_back_factors
from ashare_decision_engine.storage.baostock_market import (
    DDL,
    _read_json,
)
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.cninfo_cash_actions import _layout
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.market import (
    DAILY_INDICATOR_SPEC,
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
        raise ValueError("invalid public-indicator normalization digest")
    return ManifestRef(
        path=f"_metadata/public-indicator-normalizations/provider=baostock/normalization_sha256={digest}/manifest.json",
        sha256=digest,
    )


def _input_identity(factor_sha: str, config: str) -> str:
    return hashlib.sha256(
        canonical_bytes(
            {
                "profile": PROFILE,
                "normalizer": NORMALIZER,
                "factor_sha256": factor_sha,
                "config_sha256": config,
            }
        )
    ).hexdigest()


def _parents(connection: Any, root: Path, factor_sha: str) -> dict[str, Any]:
    _reference(factor_sha)
    parent = replay_back_factors(connection, root, factor_sha)
    ref = ManifestRef.model_validate(parent["reference"])
    return {
        "factor_reference": ref.model_dump(mode="json"),
        "factor_manifest": _read_json(_layout(root).root / ref.path, factor_sha, 131_072),
        "factor_bundle": _read_json(
            _folder(root) / f"public-factor-bundle-{parent['bundle_sha256']}.json",
            parent["bundle_sha256"],
        ),
    }


def _quality(rows: int) -> QualityReport:
    return QualityReport(
        dataset=DatasetName.DAILY_INDICATOR,
        row_count=rows,
        issues=(
            QualityIssue(
                code="OBSERVED_PUBLIC_NATIVE_INDICATOR_CANDIDATE",
                severity=QualitySeverity.WARNING,
                message="Four native indicator fields only; eight canonical fields are unavailable. Full source acceptance, security master and expected universe remain open.",
            ),
        ),
    )


def _table(bundle: dict[str, Any]) -> tuple[Any, pa.Table]:
    result = indicator_result(bundle)
    normalized = normalize_daily_indicators(result)
    table = market_records_to_arrow_table(
        cast(tuple[MarketRecord, ...], normalized.records), spec=DAILY_INDICATOR_SPEC
    )
    return result, table


def _field_counts(table: pa.Table) -> dict[str, int]:
    return {name: table.num_rows - table.column(name).null_count for _, name in FIELD_MAP}


def _report(bundle: dict[str, Any], table: pa.Table) -> bytes:
    monthly = Counter(day.strftime("%Y-%m") for day in table.column("trade_date").to_pylist())
    lines = [
        "# 公开来源日指标标准化",
        "",
        f"{table.num_rows} 个真实报价日,逐项保留完整原始17字段、固定官方说明及独立日历。",
        "换手率turn保留百分数点,不除以100;peTTM、pbMRQ、psTTM直接映射PE、PB、PS。",
        "估值倍数允许负数;原生空字符串保持null,没有用零代替。",
        "",
        f"完整来源包观察时间(UTC):{bundle['observed_at']}",
        f"标准化时间(UTC):{bundle['normalized_at']}",
        "",
        "| 原生字段 | 标准字段 | 非空条数 |",
        "|---|---|---:|",
    ]
    counts = _field_counts(table)
    lines += [f"| {native} | {name} | {counts[name]} |" for native, name in FIELD_MAP]
    lines += ["", "| 月份 | 标准日指标条数 |", "|---|---:|"]
    lines += [f"| {month} | {count} |" for month, count in sorted(monthly.items())]
    lines += [
        "",
        "以下八项保持null:" + ", ".join(UNAVAILABLE_FIELDS) + "。",
        "pcfNcfTTM只保留原始值,未当成经营现金流估值;未通过价格、成交量或换手率反推股本、市值。",
        "复权因子标准化包只是完整来源证据父级,不参与日指标数值计算。",
        "本次创建独立P2日指标候选根,不改变登记、水位、既有CSMAR或其他公开来源根。",
        f"{table.num_rows}条候选记录不等于十二个字段完整,也不等于正式数据验收。",
        "证券主数据、独立预期证券范围、完整十一项P3、每日决策及决策复盘仍未完成。",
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
    if input_sha != _input_identity(bundle["factor_reference"]["sha256"], bundle["config_sha256"]):
        raise ValueError("public-indicator input identity differs from exact evidence parent")
    report_sha = hashlib.sha256(_report(bundle, table)).hexdigest()
    return {
        "format": "baostock.observed-public-indicators-normalization.v1",
        "profile": PROFILE,
        "normalizer": NORMALIZER,
        "input_sha256": input_sha,
        "bundle_sha256": bundle_sha,
        "factor_reference": bundle["factor_reference"],
        "bronze_reference": bronze.model_dump(mode="json"),
        "batch_reference": batch.model_dump(mode="json"),
        "market_reference": commit.model_dump(mode="json"),
        "native_quote_rows": table.num_rows,
        "canonical_indicator_rows": table.num_rows,
        "field_nonnull_counts": _field_counts(table),
        "unavailable_fields": list(UNAVAILABLE_FIELDS),
        "turnover_unit": "percentage_points",
        "pcf_ncf_mapped": False,
        "observed_at": bundle["observed_at"],
        "normalized_at": bundle["normalized_at"],
        "created_at": bundle["created_at"],
        "code_version": bundle["code_version"],
        "config_sha256": bundle["config_sha256"],
        "content_sha256": canonical_market_table_content_hash(table, spec=DAILY_INDICATOR_SPEC),
        "report_reference": {
            "path": f"reports/observed-public-indicators/report_sha256={report_sha}/report.md",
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


def publish_observed_indicators(connection: Any, root: Path, factor_sha: str) -> dict[str, Any]:
    """Publish one independent dataset root; repeat calls replay first clocks."""
    layout = _layout(root)
    config = settings_sha256(load_settings(root / "configs/default.yaml"))
    input_sha = _input_identity(factor_sha, config)
    pointer = _folder(root) / f"observed-public-indicators-{input_sha}.json"
    if pointer.exists():
        raw = _read(pointer, 4096)
        ref = ManifestRef.model_validate_json(raw)
        if canonical_bytes(ref.model_dump(mode="json")) != raw:
            raise ValueError("public-indicator publication pointer changed")
        receipt = replay_observed_indicators(connection, root, ref.sha256)
        if receipt["input_sha256"] != input_sha:
            raise ValueError("public-indicator publication input differs")
        return receipt
    # Close the preflight read transaction before the independent SQL-first
    # capture transaction. Otherwise a later exception can roll back its
    # savepoint together with an implicitly opened parent-read transaction.
    # An explicitly caller-owned outer transaction keeps its normal ownership.
    with connection.transaction():
        parents = _parents(connection, root, factor_sha)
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
            raise ValueError("public-indicator persisted source closure differs")
    _write(_folder(root), f"public-indicator-bundle-{digest}.json", raw)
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
        spec=DAILY_INDICATOR_SPEC,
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
        spec=DAILY_INDICATOR_SPEC,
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
    return replay_observed_indicators(connection, root, ref.sha256)


def replay_observed_indicators(
    connection: Any, root: Path, normalization_sha: str
) -> dict[str, Any]:
    """Read-only exact SQL/evidence-parent/Bronze/Parquet/report replay."""
    layout = _layout(root)
    ref = _reference(normalization_sha)
    receipt = _read_json(layout.root / ref.path, ref.sha256, 131_072)
    digest, input_sha = receipt["bundle_sha256"], receipt["input_sha256"]
    bundle = _read_json(_folder(root) / f"public-indicator-bundle-{digest}.json", digest)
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
        bundle["factor_reference"]["sha256"],
    )
    if any(bundle.get(key) != value for key, value in parents.items()):
        raise ValueError("public-indicator native/document/calendar parent differs")
    result, table = _table(bundle)
    bronze_ref = ManifestRef.model_validate(receipt["bronze_reference"])
    bronze = load_bronze_result(layout.root, bronze_ref)
    if bronze.result != result:
        raise ValueError("public-market Bronze result differs")
    commit_ref = ManifestRef.model_validate(receipt["market_reference"])
    replayed = verify_market_dataset_replay(layout.root, commit_ref, spec=DAILY_INDICATOR_SPEC)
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
        materialized, spec=DAILY_INDICATOR_SPEC
    ) != canonical_market_table_content_hash(table, spec=DAILY_INDICATOR_SPEC):
        raise ValueError("public-market stored canonical rows differ")
    expected = _receipt(bundle, input_sha, digest, bronze_ref, batch_ref, commit_ref, table)
    if canonical_bytes(receipt) != canonical_bytes(expected):
        raise ValueError("public-indicator normalization receipt changed")
    report_ref = receipt["report_reference"]
    if _read(layout.root / report_ref["path"], 131_072) != _report(bundle, table):
        raise ValueError("public-indicator report bytes changed")
    return {
        **receipt,
        "reference": ref.model_dump(mode="json"),
        "report_path": str(layout.root / report_ref["path"]),
    }
