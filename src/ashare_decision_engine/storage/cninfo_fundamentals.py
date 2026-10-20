"""Source-bound original-income Silver publication, separate from admission.

Native PostgreSQL/Bronze remains two statements. Six normalized facts are not
registered as six received provider rows. The immutable normalization manifest
binds both counts, exact source/dictionary/Silver bytes and the actual clocks.
No operational watermark or P3 completeness authority is granted here.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.fundamental_metric_resources import (
    load_fundamental_metric_dictionary_resource,
)
from ashare_decision_engine.data.normalizers.cninfo_financial import (
    DICTIONARY_FILE,
    DICTIONARY_SHA256,
    NORMALIZER,
    PROFILE,
    normalize_original_income,
)
from ashare_decision_engine.data.providers.cninfo_financial import source_result
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    resolve_silver_reference,
)
from ashare_decision_engine.storage.bronze import load_bronze_result
from ashare_decision_engine.storage.cninfo_financial import load_evidence, store_evidence
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.fundamental_dictionary import (
    load_fundamental_metric_dictionary,
    publish_fundamental_metric_dictionary,
)
from ashare_decision_engine.storage.fundamentals import (
    load_fundamental_fact_history,
    publish_fundamental_fact_history,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.silver import SilverWriteContext


def _layout(root: Path) -> LakeLayout:
    layout = LakeLayout.from_settings(load_settings(root / "configs/default.yaml"), repo_root=root)
    layout.ensure()
    return layout


def _reference(digest: str) -> ManifestRef:
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid financial normalization digest")
    return ManifestRef(path=f"_metadata/fundamental-normalizations/provider=cninfo/normalization_sha256={digest}/manifest.json", sha256=digest)


def _record_bytes(records: Any) -> bytes:
    # Arrow fixes the Decimal scale while source multiplication may retain an
    # integral exponent. Compare exact numeric values in one representation.
    values = []
    for row in records:
        value = row.model_dump(mode="json")
        number = format(row.value, "f")
        value["value"] = number.rstrip("0").rstrip(".") if "." in number else number
        values.append(value)
    return canonical_bytes(sorted(values, key=canonical_bytes))


def _report(facts: Any, *, observed: str, normalized: str) -> bytes:
    labels = {"revenue": "营业收入", "operate_profit": "营业利润", "net_profit": "净利润(总额)"}
    lines = ["# 平安银行原始财报数据核验", "", "范围:000001.SZ,2025 年报与 2026 半年报的合并利润表。", "",
        "这是一份来源与标准化核验记录,尚未生成每日决策、交易或收益评估。", "",
        "原始单位:人民币百万元;下表统一换算为人民币元。净利润总额没有替代归母净利润。", "",
        f"实际采集时间(UTC):{observed}", f"标准化入库时间(UTC):{normalized}", "",
        "| 报告期末 | 指标 | 金额(元) | 原始披露日 | 原文 |", "|---|---|---:|---|---|"]
    for fact in sorted(facts, key=lambda row: (row.period_end, row.metric)):
        lines.append(f"| {fact.period_end} | {labels[fact.metric]} | {fact.value:,.0f} | {fact.published_at.astimezone(ZoneInfo('Asia/Shanghai')).date()} | [巨潮原文]({fact.source_document_reference}) |")
    lines.extend(["", "六条指标来自两份原始报表,不是六条供应商原始记录。每份报表的三项指标按同一版本原子校验。", "",
        "限制:更正与修订记录的完整覆盖尚未证明;资产负债表、现金流量表及其他指标未纳入本配置。", "",
        "原始披露日期与本机实际采集时间分别保留;不能据此回填历史可得性。", "",
        "本次没有更新每日数据水位、生成完整 P3 快照或授权投资行动。", ""])
    return "\n".join(lines).encode()


def _response(layout: LakeLayout, receipt: dict[str, Any], reference: ManifestRef) -> dict[str, Any]:
    return {**receipt, "reference": reference.model_dump(mode="json"),
        "report_path": str(layout.root / receipt["report_reference"]["path"])}


def publish_original_income(connection: Any, root: Path, capture_sha: str) -> dict[str, Any]:
    """Publish the pinned three-metric originals once, with no network access."""
    payload = load_evidence(root, capture_sha)
    native_receipt = store_evidence(connection, root, payload)
    layout = _layout(root)
    pointer = _folder(root) / f"financial-normalization-{capture_sha}.json"
    if pointer.exists():
        raw = _read(pointer, 4096)
        ref = ManifestRef.model_validate_json(raw)
        if canonical_bytes(ref.model_dump(mode="json")) != raw or ref != _reference(ref.sha256):
            raise ValueError("financial normalization pointer changed")
        receipt = replay_original_income(connection, root, ref.sha256)
        if receipt["capture_sha256"] != capture_sha:
            raise ValueError("financial normalization pointer selects a different source")
        return receipt
    dictionary = load_fundamental_metric_dictionary_resource(root / "configs" / DICTIONARY_FILE, expected_sha256=DICTIONARY_SHA256)
    result = source_result(payload)
    normalized = datetime.now(UTC)
    facts = normalize_original_income(payload, dictionary, normalized_at=normalized)
    bronze_ref = ManifestRef.model_validate(native_receipt["bronze_reference"])
    bronze = load_bronze_result(layout.root, bronze_ref)
    published_dictionary = publish_fundamental_metric_dictionary(layout.silver, dictionary)
    settings = load_settings(root / "configs/default.yaml")
    code = "working-tree." + hashlib.sha256(b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py")))).hexdigest()
    published = publish_fundamental_fact_history(layout=layout, records=facts,
        context=SilverWriteContext(run_ids=(result.request_id,), providers=("cninfo",),
            request_fingerprints=(result.request_fingerprint,), source_schema_fingerprints=(bronze.source_lineage.source_schema_fingerprint,),
            code_commit=code, config_hash=settings_sha256(settings), created_at=normalized))
    silver_ref = ManifestRef(path=published.manifest_path.relative_to(layout.silver).as_posix(), sha256=published.manifest_sha256)
    if _record_bytes(load_fundamental_fact_history(published.manifest_path, expected_manifest_sha256=silver_ref.sha256)) != _record_bytes(facts):
        raise ValueError("published financial facts differ from original source replay")
    markdown = _report(facts, observed=result.observed_at.isoformat(), normalized=normalized.isoformat())
    report_sha = hashlib.sha256(markdown).hexdigest()
    report_ref = {"path": f"reports/financial-evidence/report_sha256={report_sha}/report.md", "sha256": report_sha}
    publish_immutable_bytes(root=layout.root, target=layout.root / report_ref["path"], payload=markdown)
    receipt = {"format": "cninfo.original-income-normalization.v1", "profile": PROFILE, "normalizer": NORMALIZER,
        "capture_sha256": capture_sha, "bronze_reference": bronze_ref.model_dump(mode="json"),
        "dictionary_reference": published_dictionary.reference.model_dump(mode="json"),
        "reference_root": "silver", "silver_reference": silver_ref.model_dump(mode="json"),
        "report_reference": report_ref,
        "native_statement_count": len(result.rows), "canonical_fact_count": len(facts),
        "observed_at": result.observed_at.isoformat(), "normalized_at": normalized.isoformat(),
        "records_sha256": hashlib.sha256(_record_bytes(facts)).hexdigest(),
        "code_version": code, "config_sha256": settings_sha256(settings),
        "canonical_published": True, "operationally_registered": False,
        "correction_population_attested": False, "p3_complete": False, "policy_use_authorized": False,
        "actionable": False, "execution_authorized": False}
    raw = canonical_bytes(receipt)
    reference = _reference(hashlib.sha256(raw).hexdigest())
    publish_immutable_bytes(root=layout.root, target=layout.root / reference.path, payload=raw)
    # Publication identity and all artifacts must replay before becoming discoverable.
    verified = replay_original_income(connection, root, reference.sha256)
    _write(pointer.parent, pointer.name, canonical_bytes(reference.model_dump(mode="json")))
    return verified


def replay_original_income(connection: Any, root: Path, normalization_sha: str) -> dict[str, Any]:
    """Rebuild typed facts from pinned PostgreSQL/Bronze/table/dictionary evidence."""
    layout = _layout(root)
    reference = _reference(normalization_sha)
    _, raw = read_regular_file_without_symlinks(layout.root / reference.path)
    receipt = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != reference.sha256 or canonical_bytes(receipt) != raw:
        raise ValueError("financial normalization manifest changed")
    expected_keys = {"format", "profile", "normalizer", "capture_sha256", "bronze_reference", "dictionary_reference",
        "reference_root", "silver_reference", "report_reference", "native_statement_count", "canonical_fact_count",
        "observed_at", "normalized_at", "records_sha256", "code_version", "config_sha256", "canonical_published",
        "operationally_registered", "correction_population_attested", "p3_complete", "policy_use_authorized", "actionable", "execution_authorized"}
    if (set(receipt) != expected_keys or receipt["format"] != "cninfo.original-income-normalization.v1"
        or receipt["profile"] != PROFILE or receipt["normalizer"] != NORMALIZER or receipt["reference_root"] != "silver"
        or receipt["canonical_published"] is not True or any(receipt[key] is not False for key in (
            "operationally_registered", "correction_population_attested", "p3_complete", "policy_use_authorized", "actionable", "execution_authorized"))):
        raise ValueError("financial normalization profile or authority changed")
    payload = load_evidence(root, receipt["capture_sha256"])
    native_receipt = store_evidence(connection, root, payload)
    if receipt["bronze_reference"] != native_receipt["bronze_reference"]:
        raise ValueError("financial normalization Bronze differs from native evidence")
    dictionary = load_fundamental_metric_dictionary(layout.silver, ManifestRef.model_validate(receipt["dictionary_reference"])).dictionary
    normalized = datetime.fromisoformat(receipt["normalized_at"])
    facts = normalize_original_income(payload, dictionary, normalized_at=normalized)
    result = source_result(payload)
    silver_ref = ManifestRef.model_validate(receipt["silver_reference"])
    silver_path = resolve_silver_reference(layout, silver_ref)
    replayed = load_fundamental_fact_history(silver_path, expected_manifest_sha256=silver_ref.sha256)
    if (_record_bytes(replayed) != _record_bytes(facts)
        or receipt["records_sha256"] != hashlib.sha256(_record_bytes(facts)).hexdigest()
        or receipt["observed_at"] != result.observed_at.isoformat()
        or type(receipt["native_statement_count"]) is not int or receipt["native_statement_count"] != len(result.rows)
        or type(receipt["canonical_fact_count"]) is not int or receipt["canonical_fact_count"] != len(facts)):
        raise ValueError("financial native count, facts or clocks differ from replay")
    manifest = json.loads(silver_path.read_bytes())
    bronze = load_bronze_result(layout.root, ManifestRef.model_validate(receipt["bronze_reference"]))
    if (manifest["run_ids"] != [result.request_id] or manifest["providers"] != ["cninfo"]
        or manifest["request_fingerprints"] != [result.request_fingerprint]
        or manifest["source_schema_fingerprints"] != [bronze.source_lineage.source_schema_fingerprint]
        or manifest["code_commit"] != receipt["code_version"] or manifest["config_hash"] != receipt["config_sha256"]
        or datetime.fromisoformat(manifest["created_at"]) != normalized):
        raise ValueError("financial Silver publication lineage differs")
    report_ref = receipt["report_reference"]
    if (type(report_ref) is not dict or set(report_ref) != {"path", "sha256"}
        or type(report_ref["sha256"]) is not str or re.fullmatch(r"[0-9a-f]{64}", report_ref["sha256"]) is None
        or report_ref["path"] != f"reports/financial-evidence/report_sha256={report_ref['sha256']}/report.md"):
        raise ValueError("financial report reference path differs")
    _, markdown = read_regular_file_without_symlinks(layout.root / report_ref["path"])
    if (hashlib.sha256(markdown).hexdigest() != report_ref["sha256"]
        or markdown != _report(facts, observed=receipt["observed_at"], normalized=receipt["normalized_at"])):
        raise ValueError("financial report differs from normalized facts")
    return _response(layout, cast(dict[str, Any], receipt), reference)
