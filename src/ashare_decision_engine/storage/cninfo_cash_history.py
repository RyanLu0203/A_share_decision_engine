"""Observed cash source bundles in PostgreSQL/Bronze and typed Silver.

Publication is candidate research input, not revision-population acceptance.
Replay is read-only and requires every original native and supporting parent.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.config import load_settings, settings_sha256
from ashare_decision_engine.data.normalizers.cninfo_cash_actions import (
    NORMALIZER,
    normalize_observed_cash,
)
from ashare_decision_engine.data.providers.cninfo_cash_snapshots import PROFILE, source_result
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import (
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    resolve_silver_reference,
)
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.cninfo_cash_actions import _layout, _load, replay_evidence
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.manifest import load_manifest
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.qualified_cash_actions import (
    load_qualified_cash_history,
    publish_qualified_cash_history,
)
from ashare_decision_engine.storage.silver import SilverWriteContext

DDL = """
CREATE TABLE IF NOT EXISTS csmar.public_cash_snapshot_evidence (
    bundle_sha256 text PRIMARY KEY CHECK (bundle_sha256 ~ '^[0-9a-f]{64}$'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 1048576),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def _reference(digest: str) -> ManifestRef:
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid observed cash normalization digest")
    return ManifestRef(
        path=f"_metadata/cash-normalizations/provider=cninfo/normalization_sha256={digest}/manifest.json",
        sha256=digest,
    )


def _records_bytes(records: Any) -> bytes:
    values = []
    for record in records:
        value = record.model_dump(mode="json")
        amount = format(record.terms[0].gross_cash_per_share_cny, "f")
        value["terms"][0]["gross_cash_per_share_cny"] = (
            amount.rstrip("0").rstrip(".") if "." in amount else amount
        )
        values.append(value)
    return canonical_bytes(sorted(values, key=canonical_bytes))


def _report(records: Any, observed: str, normalized: str) -> bytes:
    lines = [
        "# 平安银行真实公司行动标准记录",
        "",
        "四份完整实施公告已转为按派发渠道区分的标准记录。这是研究候选数据,不是每日投资决策。",
        "",
        f"完整来源包实际观察时间(UTC):{observed}",
        f"标准化时间(UTC):{normalized}",
        "",
        "| 原分配方案ID | 实施公告 | 每股税前现金(元) | 登记日 | 除息日 | 公司自派日期 |",
        "|---|---|---:|---|---|---|",
    ]
    for r in records:
        unknown = any(c.payment_date is None for c in r.schedule.cash_payment_channels)
        direct = "原文未写明" if unknown else "不适用"
        lines.append(
            f"| {r.source_action_id} | [巨潮 {r.source_document_id}]({r.source_document_reference}) | {r.terms[0].gross_cash_per_share_cny} | {r.schedule.entitlement_record_date} | {r.schedule.ex_entitlement_date} | {direct} |"
        )
    lines += [
        "",
        "四份方案与两份年度股东会决议只用于核对行动身份、当次金额、股本与审批依据;不是六条完整行动修订。",
        "修订序号0仅表示本机首次观察的完整实施版本,不声称这是最早的历史版本。",
        "来源包保留每份公告各自的真实采集时间;标准记录的可得时间采用本次完整来源包观察时钟,不会回填到历史披露日。",
        "公司自派日期未知仍保持未知;没有计算税额、权益、到账、复权因子、成交或收益。",
        "更正、替代及全部行动的覆盖尚未正式验收。十一项 P3 输入、每日决策和决策复盘仍需独立通过。",
        "",
    ]
    return "\n".join(lines).encode()


def _receipt(
    *,
    parents: dict[str, str],
    bundle_sha: str,
    bronze: ManifestRef,
    silver: ManifestRef,
    result: Any,
    records: Any,
    normalized: datetime,
    code: str,
    config: str,
) -> dict[str, Any]:
    markdown = _report(records, result.observed_at.isoformat(), normalized.isoformat())
    report_sha = hashlib.sha256(markdown).hexdigest()
    return {
        "format": "cninfo.observed-cash-normalization.v1",
        "profile": PROFILE,
        "normalizer": NORMALIZER,
        "parents": parents,
        "bundle_sha256": bundle_sha,
        "bronze_reference": bronze.model_dump(mode="json"),
        "silver_reference": silver.model_dump(mode="json"),
        "reference_root": "silver",
        "native_implementation_count": len(result.rows),
        "supporting_document_count": 6,
        "canonical_action_count": len(records),
        "observed_at": result.observed_at.isoformat(),
        "normalized_at": normalized.isoformat(),
        "records_sha256": hashlib.sha256(_records_bytes(records)).hexdigest(),
        "code_version": code,
        "config_sha256": config,
        "report_reference": {
            "path": f"reports/observed-cash-actions/report_sha256={report_sha}/report.md",
            "sha256": report_sha,
        },
        "revision_sequence_basis": "first_observed_complete_implementation_only.v1",
        "source_action_id_basis": "source_original_plan_document_id.v1",
        "canonical_published": True,
        "operationally_registered": False,
        "revision_population_attested": False,
        "source_acceptance_complete": False,
        "p3_complete": False,
        "policy_use_authorized": False,
        "actionable": False,
        "execution_authorized": False,
    }


def _parents(connection: Any, root: Path, parents: dict[str, str]) -> dict[str, Any]:
    if set(parents) != {"implementation", "plans", "approvals"}:
        raise ValueError("observed cash source parents differ")
    replay_evidence(connection, root, parents["implementation"])
    return {
        "implementation": _load(root, "cash-action-source", parents["implementation"]),
        "plans": _load(root, "cash-action-plan-chain-candidate", parents["plans"]),
        "approvals": _load(
            root, "cash-action-shareholder-approval-candidate", parents["approvals"]
        ),
    }


def publish_observed_cash(
    connection: Any, root: Path, capture_sha: str, plan_sha: str, approval_sha: str
) -> dict[str, Any]:
    parents = {"implementation": capture_sha, "plans": plan_sha, "approvals": approval_sha}
    parent_sources = _parents(connection, root, parents)
    pointer_hash = hashlib.sha256(
        canonical_bytes({"profile": PROFILE, "parents": parents})
    ).hexdigest()
    pointer = _folder(root) / f"observed-cash-normalization-{pointer_hash}.json"
    if pointer.exists():
        raw = _read(pointer, 4096)
        ref = ManifestRef.model_validate_json(raw)
        if ref != _reference(ref.sha256) or canonical_bytes(ref.model_dump(mode="json")) != raw:
            raise ValueError("observed cash normalization pointer changed")
        receipt = replay_observed_cash(connection, root, ref.sha256)
        if receipt["parents"] != parents:
            raise ValueError("observed cash pointer selects different parents")
        return receipt
    bundle = {"profile": PROFILE, **parent_sources, "observed_at": datetime.now(UTC).isoformat()}
    result = source_result(bundle)
    raw = canonical_bytes(bundle)
    bundle_sha = hashlib.sha256(raw).hexdigest()
    if len(raw) > 1_048_576:
        raise ValueError("observed cash source bundle exceeds storage budget")
    with connection.transaction():
        connection.execute(DDL)
        connection.execute(
            "INSERT INTO csmar.public_cash_snapshot_evidence(bundle_sha256,source_bytes,observed_at) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
            (bundle_sha, raw, result.observed_at),
        )
        saved = connection.execute(
            "SELECT source_bytes,observed_at FROM csmar.public_cash_snapshot_evidence WHERE bundle_sha256=%s",
            (bundle_sha,),
        ).fetchone()
        if saved is None or bytes(saved[0]) != raw or saved[1] != result.observed_at:
            raise ValueError("observed cash PostgreSQL bundle changed")
    _write(_folder(root), f"cash-snapshot-bundle-{bundle_sha}.json", raw)
    layout = _layout(root)
    layout.ensure()
    bronze = publish_bronze_result(layout=layout, result=result)
    normalized = datetime.now(UTC)
    records = normalize_observed_cash(result, normalized_at=normalized)
    code = (
        "working-tree."
        + hashlib.sha256(
            b"".join(p.read_bytes() for p in sorted((root / "src").rglob("*.py")))
        ).hexdigest()
    )
    config = settings_sha256(load_settings(root / "configs/default.yaml"))
    published = publish_qualified_cash_history(
        layout=layout,
        records=records,
        context=SilverWriteContext(
            run_ids=(result.request_id,),
            providers=(result.provider,),
            request_fingerprints=(result.request_fingerprint,),
            source_schema_fingerprints=(bronze.source_lineage.source_schema_fingerprint,),
            code_commit=code,
            config_hash=config,
            created_at=normalized,
        ),
    )
    silver = ManifestRef(
        path=published.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=published.manifest_sha256,
    )
    receipt = _receipt(
        parents=parents,
        bundle_sha=bundle_sha,
        bronze=bronze.reference,
        silver=silver,
        result=result,
        records=records,
        normalized=normalized,
        code=code,
        config=config,
    )
    report = receipt["report_reference"]
    publish_immutable_bytes(
        root=layout.root,
        target=layout.root / report["path"],
        payload=_report(records, receipt["observed_at"], receipt["normalized_at"]),
    )
    receipt_bytes = canonical_bytes(receipt)
    ref = _reference(hashlib.sha256(receipt_bytes).hexdigest())
    publish_immutable_bytes(root=layout.root, target=layout.root / ref.path, payload=receipt_bytes)
    verified = replay_observed_cash(connection, root, ref.sha256)
    _write(pointer.parent, pointer.name, canonical_bytes(ref.model_dump(mode="json")))
    return verified


def replay_observed_cash(connection: Any, root: Path, normalization_sha: str) -> dict[str, Any]:
    """Recompute source/PIT/domain/quality/lineage/report without repair or network."""
    layout = _layout(root)
    ref = _reference(normalization_sha)
    _, raw = read_regular_file_without_symlinks(layout.root / ref.path)
    receipt = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != ref.sha256 or canonical_bytes(receipt) != raw:
        raise ValueError("observed cash normalization manifest changed")
    parent_sources = _parents(connection, root, receipt["parents"])
    bundle = _load(root, "cash-snapshot-bundle", receipt["bundle_sha256"])
    if any(bundle[k] != v for k, v in parent_sources.items()):
        raise ValueError("observed cash source bundle differs from original parents")
    result = source_result(bundle)
    saved = connection.execute(
        "SELECT source_bytes,observed_at FROM csmar.public_cash_snapshot_evidence WHERE bundle_sha256=%s",
        (receipt["bundle_sha256"],),
    ).fetchone()
    if (
        saved is None
        or bytes(saved[0]) != canonical_bytes(bundle)
        or saved[1] != result.observed_at
    ):
        raise ValueError("observed cash PostgreSQL replay differs")
    bronze_ref = ManifestRef.model_validate(receipt["bronze_reference"])
    bronze = load_bronze_result(layout.root, bronze_ref)
    if bronze.result != result:
        raise ValueError("observed cash Bronze differs from source replay")
    normalized = datetime.fromisoformat(receipt["normalized_at"])
    records = normalize_observed_cash(result, normalized_at=normalized)
    silver = ManifestRef.model_validate(receipt["silver_reference"])
    silver_path = resolve_silver_reference(layout, silver)
    replayed = load_qualified_cash_history(silver_path, expected_manifest_sha256=silver.sha256)
    manifest = load_manifest(silver_path, expected_sha256=silver.sha256, verify_files=True).manifest
    if (
        _records_bytes(replayed) != _records_bytes(records)
        or manifest.run_ids != (result.request_id,)
        or manifest.providers != (result.provider,)
        or manifest.request_fingerprints != (result.request_fingerprint,)
        or manifest.source_schema_fingerprints != (bronze.source_lineage.source_schema_fingerprint,)
        or manifest.created_at != normalized
        or manifest.code_commit != receipt["code_version"]
        or manifest.config_hash != receipt["config_sha256"]
    ):
        raise ValueError("observed cash Silver records or lineage differ")
    expected = _receipt(
        parents=receipt["parents"],
        bundle_sha=receipt["bundle_sha256"],
        bronze=bronze_ref,
        silver=silver,
        result=result,
        records=records,
        normalized=normalized,
        code=manifest.code_commit,
        config=manifest.config_hash,
    )
    if canonical_bytes(expected) != raw:
        raise ValueError("observed cash counts, clocks, profile or authority differ")
    report = expected["report_reference"]
    _, markdown = read_regular_file_without_symlinks(layout.root / report["path"])
    if markdown != _report(records, expected["observed_at"], expected["normalized_at"]):
        raise ValueError("observed cash report differs")
    return {
        **receipt,
        "reference": ref.model_dump(mode="json"),
        "report_path": str(layout.root / report["path"]),
    }
