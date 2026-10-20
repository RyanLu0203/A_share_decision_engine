"""Immutable price-change artifacts from exactly retained observed sources.

SQL remains source/operational storage. Derived feature rows live in Parquet;
publication performs no source selection, watermark or decision journal writes.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.providers.baostock_observed import source_clock
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.features.provider_price_returns import (
    POLICY,
    POLICY_PARAMETERS,
    SCHEMA,
    SCHEMA_VERSION,
    ProviderPriceReturnBatch,
    derive_provider_price_returns,
)
from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes
from ashare_decision_engine.storage.analytics_catalog import (
    MarketHeadBinding,
    open_verified_market_catalog,
)
from ashare_decision_engine.storage.baostock_factors import replay_back_factors
from ashare_decision_engine.storage.baostock_market import _read_json, replay_observed_bars
from ashare_decision_engine.storage.cninfo_cash_actions import _layout
from ashare_decision_engine.storage.csmar_contract import _read
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _reference(digest: str) -> ManifestRef:
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid provider-price-return feature digest")
    return ManifestRef(
        path=f"gold/provider-price-returns/feature_sha256={digest}/manifest.json", sha256=digest
    )


def _json_value(value: Any) -> Any:
    if isinstance(value, (Decimal, date, datetime)):
        return str(value) if isinstance(value, Decimal) else value.isoformat()
    if isinstance(value, list):
        return [_json_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_value(v) for k, v in value.items()}
    return value


def _content_hash(table: pa.Table) -> str:
    return _hash(canonical_bytes(_json_value(table.to_pylist())))


def _derive(
    connection: Any, root: Path, factor_sha: str, decision_time: datetime
) -> tuple[dict[str, Any], dict[str, Any], ProviderPriceReturnBatch]:
    # The full retained source profile proves the calendar and the actual
    # factor method before any generic canonical-input arithmetic runs.
    factor = replay_back_factors(connection, root, factor_sha)
    bar = replay_observed_bars(connection, root, factor["bar_reference"]["sha256"])
    heads = tuple(
        sorted(
            (
                MarketHeadBinding(
                    DatasetName.DAILY_BAR, ManifestRef.model_validate(bar["market_reference"])
                ),
                MarketHeadBinding(
                    DatasetName.ADJUSTMENT_FACTOR,
                    ManifestRef.model_validate(factor["market_reference"]),
                ),
            ),
            key=lambda h: h.dataset.value,
        )
    )
    with open_verified_market_catalog(
        _layout(root).root, heads, decision_time=decision_time
    ) as catalog:
        days = catalog.table_arrow(DatasetName.DAILY_BAR).column("trade_date").to_pylist()
        if not days:
            raise ValueError("observed price-change scope has no PIT-visible bars")
        batch = derive_provider_price_returns(
            catalog,
            history_start_date=min(days),
            output_start_date=min(days),
            end_date=max(days),
            symbols=("000001.SZ",),
        )
    if (
        batch.table.num_rows != bar["canonical_bar_rows"]
        or batch.table.num_rows != factor["canonical_factor_rows"]
    ):
        raise ValueError("observed price-change scope lost native source rows")
    return factor, bar, batch


def _report(factor: dict[str, Any], bar: dict[str, Any], batch: ProviderPriceReturnBatch) -> bytes:
    rows = batch.table.to_pylist()
    anchors = sum(r["provider_adjusted_price_return"] is None for r in rows)
    lines = [
        "# 公开来源复权价格变动研究",
        "",
        f"证券:000001.SZ;范围:{batch.history_start_date} 至 {batch.end_date}。",
        f"明确知识截止时间(UTC):{batch.decision_time.isoformat()}",
        f"{len(rows)} 条标准记录:{len(rows) - anchors} 条可计算价格变动,{anchors} 条无前置观察的空锚点。",
        f"规则:{POLICY};上游质量:{batch.quality_status.value}。",
        "",
        "按当前未复权收盘价乘当日原生后复权价格因子,与前一条真实收盘价乘对应因子比较。",
        "只对最后的小数收益率按1e-12四舍六入五成双;前收参考价不参与计算。",
        "这是提供方复权价格变动,不证明分红再投资、税后回报、付款到账或账户NAV。",
        "日历及方法依据从已留存的报价/因子标准化包完整只读回放;历史报价的可得性不回填。",
        "",
        "| 日期 | 前一真实观察日 | 前收盘(元) | 当前收盘(元) | 复权价格变动(%) |",
        "|---|---|---:|---:|---:|",
    ]
    examples = {r["trade_date"]: r for r in rows[-5:]}
    examples.update(
        {
            r["trade_date"]: r
            for r in rows
            if r["previous_back_price_factor"] is not None
            and r["previous_back_price_factor"] != r["back_price_factor"]
        }
    )
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.rounding = ROUND_HALF_EVEN
        for row in sorted(examples.values(), key=lambda r: r["trade_date"]):
            change = row["provider_adjusted_price_return"]
            label = "空值" if change is None else format(change * 100, ".6f")
            lines.append(
                f"| {row['trade_date']} | {row['previous_trade_date']} | {row['previous_close_cny']} | {row['close_cny']} | {label} |"
            )
    lines += [
        "",
        f"行情标准化来源:{bar['reference']['sha256']}",
        f"因子标准化来源:{factor['reference']['sha256']}",
        "",
        "本产物为独立研究特征,没有替换既有Tushare收益规则、P4/P5工厂、十一项P3输入或活动水位。",
        "正式来源验收、完整证券/风险历史与独立预期证券范围仍待补齐;每日决策及决策复盘尚未产出。",
        "",
    ]
    return "\n".join(lines).encode()


def _manifest(
    factor: dict[str, Any],
    bar: dict[str, Any],
    batch: ProviderPriceReturnBatch,
    parquet_sha: str,
    size: int,
    code_version: str,
) -> dict[str, Any]:
    report = _report(factor, bar, batch)
    report_sha = _hash(report)
    rows = batch.table.to_pylist()
    return {
        "format": "observed-provider-price-return-artifact.v1",
        "policy_version": POLICY,
        "policy_parameters": dict(POLICY_PARAMETERS),
        "schema_version": SCHEMA_VERSION,
        "schema_sha256": _hash(SCHEMA.serialize().to_pybytes()),
        "decision_time": batch.decision_time.isoformat(),
        "history_start_date": batch.history_start_date.isoformat(),
        "output_start_date": batch.output_start_date.isoformat(),
        "end_date": batch.end_date.isoformat(),
        "symbols": list(batch.symbols or ()),
        "code_version": code_version,
        "daily_bar_normalization": bar["reference"],
        "factor_normalization": factor["reference"],
        "daily_bar_head": bar["market_reference"],
        "factor_head": factor["market_reference"],
        "row_count": len(rows),
        "valid_price_change_rows": sum(r["return_status"] == "OK" for r in rows),
        "null_anchor_rows": sum(r["return_status"] == "NO_PREVIOUS_INPUT_BAR" for r in rows),
        "quality_status": batch.quality_status.value,
        "content_sha256": _content_hash(batch.table),
        "parquet_reference": {
            "path": f"gold/provider-price-returns/data_sha256={parquet_sha}/part-00000.parquet",
            "sha256": parquet_sha,
            "byte_size": size,
        },
        "report_reference": {
            "path": f"reports/provider-price-returns/report_sha256={report_sha}/report.md",
            "sha256": report_sha,
        },
        "investor_total_return_attested": False,
        "policy_use_authorized": False,
        "operationally_registered": False,
        "default_watermark_changed": False,
        "source_acceptance_complete": False,
        "p3_complete": False,
        "actionable": False,
        "execution_authorized": False,
    }


def publish_observed_price_returns(
    connection: Any, root: Path, factor_sha: str, decision_time: datetime
) -> dict[str, Any]:
    """Publish an immutable feature at an explicit actual knowledge cutoff."""
    decision = source_clock(decision_time.isoformat())
    with connection.transaction():
        factor, bar, batch = _derive(connection, root, factor_sha, decision)
    sink = pa.BufferOutputStream()
    pq.write_table(batch.table, sink, compression="zstd", version="2.6", store_schema=True)
    raw_parquet = sink.getvalue().to_pybytes()
    code = "working-tree." + _hash(
        b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py")))
    )
    manifest = _manifest(factor, bar, batch, _hash(raw_parquet), len(raw_parquet), code)
    raw = canonical_bytes(manifest)
    ref = _reference(_hash(raw))
    layout = _layout(root)
    if (layout.root / ref.path).exists():
        return replay_observed_price_returns(connection, root, ref.sha256)
    for file_ref, payload in [
        (manifest["parquet_reference"], raw_parquet),
        (manifest["report_reference"], _report(factor, bar, batch)),
    ]:
        publish_immutable_bytes(
            root=layout.root, target=layout.root / file_ref["path"], payload=payload
        )
    publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=raw)
    return replay_observed_price_returns(connection, root, ref.sha256)


def replay_observed_price_returns(connection: Any, root: Path, feature_sha: str) -> dict[str, Any]:
    """Read-only SQL/source/Parquet/method replay; missing evidence fails."""
    layout = _layout(root)
    ref = _reference(feature_sha)
    manifest = _read_json(layout.root / ref.path, ref.sha256, 131_072)
    code = manifest["code_version"]
    if type(code) is not str or re.fullmatch(r"working-tree\.[0-9a-f]{64}", code) is None:
        raise ValueError("provider-price-return code provenance differs")
    decision = source_clock(manifest["decision_time"])
    factor, bar, batch = _derive(
        connection, root, manifest["factor_normalization"]["sha256"], decision
    )
    pqref = manifest["parquet_reference"]
    digest = pqref["sha256"]
    _reference(digest)
    expected_path = f"gold/provider-price-returns/data_sha256={digest}/part-00000.parquet"
    if pqref["path"] != expected_path:
        raise ValueError("provider-price-return Parquet reference differs")
    raw = _read(layout.root / expected_path, 4_194_304)
    if (
        _hash(raw) != digest
        or type(pqref["byte_size"]) is not int
        or len(raw) != pqref["byte_size"]
    ):
        raise ValueError("provider-price-return Parquet bytes differ")
    table = pq.read_table(pa.BufferReader(raw))
    if not table.equals(batch.table, check_metadata=True):
        raise ValueError("provider-price-return stored rows differ from exact source derivation")
    expected = _manifest(factor, bar, batch, digest, len(raw), code)
    if canonical_bytes(expected) != canonical_bytes(manifest):
        raise ValueError("provider-price-return manifest changed")
    report_ref = expected["report_reference"]
    if _read(layout.root / report_ref["path"], 131_072) != _report(factor, bar, batch):
        raise ValueError("provider-price-return report changed")
    return {
        **manifest,
        "reference": ref.model_dump(mode="json"),
        "report_path": str(layout.root / report_ref["path"]),
    }
