"""Native cash-notice PostgreSQL/Bronze evidence, with no Silver/state admission."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, cast

from ashare_decision_engine.config import load_settings
from ashare_decision_engine.data.providers.cninfo_cash_actions import (
    PARSER,
    PROFILE,
    UNIT_RULE,
    capture,
    source_result,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes
from ashare_decision_engine.storage.bronze import load_bronze_result, publish_bronze_result
from ashare_decision_engine.storage.csmar_contract import _folder, _read, _write
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

DDL = """
CREATE TABLE IF NOT EXISTS csmar.public_cash_action_evidence (
    capture_sha256 text PRIMARY KEY CHECK (capture_sha256 ~ '^[0-9a-f]{64}$'),
    profile text NOT NULL CHECK (profile = 'cninfo.000001-cash-implementation-evidence.v1'),
    source_bytes bytea NOT NULL CHECK (octet_length(source_bytes) BETWEEN 1 AND 1048576),
    observed_at timestamptz NOT NULL,
    stored_at timestamptz NOT NULL DEFAULT now(),
    canonical_published boolean NOT NULL DEFAULT false CHECK (NOT canonical_published),
    policy_use_authorized boolean NOT NULL DEFAULT false CHECK (NOT policy_use_authorized)
);
"""


def _load(root: Path, name: str, digest: str) -> dict[str, Any]:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid cash-action evidence digest")
    raw = _read(_folder(root) / f"{name}-{digest}.json", 1_048_576)
    value = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != digest or canonical_bytes(value) != raw:
        raise ValueError("cash-action source bytes changed")
    return cast(dict[str, Any], value)


def load_population(root: Path, digest: str) -> list[dict[str, Any]]:
    composite = _load(root, "disclosure-population-composite", digest)
    # Resolve hash-named files within the private evidence root, not paths from
    # a metadata envelope. The complete native component contents are retained.
    return [_load(root, "financial-disclosure-population", row["sha256"])
            for row in composite["source_references"]]


def _report(result: Any) -> bytes:
    lines = ["# 真实权益分派公告条款核验", "",
        "范围:000001.SZ 的四份已核查实施公告。这是原始来源记录,不是 P3 公司行动准入或每日决策。", "",
        f"本批实际观察时间(UTC):{result.observed_at.isoformat()}", "",
        "| 实施公告 | 本次每10股税前现金(元) | 登记日 | 除息日 | 中登代派到账日 | 公司自派日期 |",
        "|---|---:|---|---|---|---|"]
    for row in result.model_dump(mode="json")["rows"]:
        direct = "未写明,不能沿用中登日期" if row["issuer_direct_payees"] else "不适用"
        lines.append(f"| [巨潮 {row['source_notice_id']}]({row['source_url']}) | {row['cash_per_ten_source_cny']} | {row['record_date']} | {row['ex_date']} | {row['clearing_cash_payment_date']} | {direct} |")
    lines += ["", "每股税前金额按公告的“每10股”明确换算;全年累计分红不会代替本次实施金额。",
        "公告所述不送红股、不以公积金转增股本及各自派股东名称保存在完整来源投影中。",
        "所得税因持有人而异,本流程不计算税额、持仓权益、应收现金或实际到账。",
        "实施公告不等于完成支付,日期已经过去也不会自动改写为已完成。",
        "更正与替代版本覆盖及按派发渠道区分的完整标准模型尚未验收;没有写入 Silver、数据水位或完整 P3 快照。", ""]
    return "\n".join(lines).encode()


def _receipt(result: Any, digest: str, bronze: ManifestRef, report: dict[str, str]) -> dict[str, Any]:
    return {"format": "cninfo.cash-action-source-evidence.v1", "profile": PROFILE,
        "parser": PARSER, "unit_rule": UNIT_RULE, "capture_sha256": digest,
        "bronze_reference": bronze.model_dump(mode="json"), "native_document_count": len(result.rows),
        "native_action_notices": result.model_dump(mode="json")["rows"], "source_run_id": result.request_id,
        "observed_at": result.observed_at.isoformat(), "report_reference": report,
        "metadata_interval_count": 22, "native_metadata_count": 153,
        "complete_notice_page_texts_retained": True, "document_bodies_retained": False,
        "full_pdf_offline_reparse": False, "metadata_interval_coverage_replayed": True,
        "action_revision_population_attested": False, "payment_channel_qualified_schedule_required": True,
        "canonical_published": False, "operationally_registered": False, "p3_complete": False,
        "policy_use_authorized": False, "actionable": False, "execution_authorized": False}


def _layout(root: Path) -> LakeLayout:
    return LakeLayout.from_settings(load_settings(root / "configs/default.yaml"), repo_root=root)


def replay_evidence(connection: Any, root: Path, digest: str) -> dict[str, Any]:
    """Read and verify SQL, complete source projection, Bronze and report bytes."""
    payload = _load(root, "cash-action-source", digest)
    result = source_result(payload)
    saved = connection.execute("SELECT source_bytes,observed_at FROM csmar.public_cash_action_evidence WHERE capture_sha256=%s",
                               (digest,)).fetchone()
    if saved is None or bytes(saved[0]) != canonical_bytes(payload) or saved[1] != result.observed_at:
        raise ValueError("PostgreSQL cash-action evidence replay mismatch")
    raw = _read(_folder(root) / f"cash-action-receipt-{digest}.json", 131_072)
    receipt = json.loads(raw)
    layout = _layout(root)
    bronze_ref = ManifestRef.model_validate(receipt["bronze_reference"])
    bronze = load_bronze_result(layout.root, bronze_ref)
    markdown = _report(result)
    report_sha = hashlib.sha256(markdown).hexdigest()
    report_ref = {"path": f"reports/cash-action-evidence/report_sha256={report_sha}/report.md", "sha256": report_sha}
    if (bronze.result != result or canonical_bytes(_receipt(result, digest, bronze_ref, report_ref)) != raw
        or _read(layout.root / report_ref["path"], 131_072) != markdown):
        raise ValueError("cash-action receipt, Bronze or report differs from exact source replay")
    return {**receipt, "report_path": str(layout.root / report_ref["path"])}


def store_evidence(connection: Any, root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    result = source_result(payload)
    raw = canonical_bytes(payload)
    if len(raw) > 1_048_576:
        raise ValueError("cash-action source capsule exceeds storage budget")
    digest = hashlib.sha256(raw).hexdigest()
    folder = _folder(root)
    _write(folder, f"cash-action-source-{digest}.json", raw)
    if (folder / f"cash-action-receipt-{digest}.json").exists():
        return replay_evidence(connection, root, digest)
    with connection.transaction():
        connection.execute(DDL)
        connection.execute("INSERT INTO csmar.public_cash_action_evidence(capture_sha256,profile,source_bytes,observed_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                           (digest, PROFILE, raw, result.observed_at))
        saved = connection.execute("SELECT source_bytes,observed_at FROM csmar.public_cash_action_evidence WHERE capture_sha256=%s",
                                   (digest,)).fetchone()
        if saved is None or bytes(saved[0]) != raw or saved[1] != result.observed_at:
            raise ValueError("PostgreSQL cash-action source bytes changed")
    layout = _layout(root)
    layout.ensure()
    bronze = publish_bronze_result(layout=layout, result=result)
    markdown = _report(result)
    report_sha = hashlib.sha256(markdown).hexdigest()
    report_ref = {"path": f"reports/cash-action-evidence/report_sha256={report_sha}/report.md", "sha256": report_sha}
    publish_immutable_bytes(root=layout.root, target=layout.root / report_ref["path"], payload=markdown)
    receipt = _receipt(result, digest, bronze.reference, report_ref)
    _write(folder, f"cash-action-receipt-{digest}.json", canonical_bytes(receipt))
    return replay_evidence(connection, root, digest)


def capture_evidence(connection: Any, root: Path, population_sha: str) -> dict[str, Any]:
    return store_evidence(connection, root, capture(load_population(root, population_sha)))


def import_evidence(connection: Any, root: Path, digest: str) -> dict[str, Any]:
    return store_evidence(connection, root, _load(root, "cash-action-source", digest))
