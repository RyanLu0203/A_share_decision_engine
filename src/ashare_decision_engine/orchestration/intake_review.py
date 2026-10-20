"""After-close operational review of a blocked daily intake, without fake P&L.

This never changes the original report or P6's close-to-next-open assessment.
A source-intake failure has no P8 actions, fills or portfolio return to score.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.orchestration.contracts import (
    DailyRunMode,
    FailureCategory,
    canonical_model_bytes,
)
from ashare_decision_engine.orchestration.daily_intake import _stages
from ashare_decision_engine.reporting.daily import build_failure_report
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc,
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


def review_blocked_intake(
    layout: LakeLayout, reference: ManifestRef, *, clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    expected = f"reports/daily-intake/intake_id={reference.sha256}/manifest.json"
    if reference.path != expected:
        raise ValueError("not a daily intake reference")
    path, raw = read_regular_file_without_symlinks(layout.root/reference.path)
    content = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != reference.sha256 or canonical_json_bytes(content) != raw
        or content.get("format") != "daily-input-preparation.v1" or content.get("status") != "BLOCKED"
        or not content.get("blockers") or content.get("decision_snapshot_reference") is not None
        or content.get("actionable") is not False or content.get("execution_authorized") is not False):
        raise ValueError("blocked intake manifest failed replay")
    _, report_raw = read_regular_file_without_symlinks(path.parent/"report.json")
    report = build_failure_report(run_id=reference.sha256,
        decision_time=datetime.fromisoformat(content["decision_time"]), mode=DailyRunMode.HISTORICAL_DRY_RUN,
        stages=_stages(), failure_category=FailureCategory.CRITICAL_INPUT,
        warnings=tuple(sorted(set(content["blockers"]) | {"INPUT_PREPARATION_ONLY_NO_P9_DECISION_RUN"})))
    if canonical_model_bytes(report) != report_raw:
        raise ValueError("intake report does not match its manifest")
    reviewed = aware_utc((clock or (lambda: datetime.now(UTC)))(), field_name="reviewed_at")
    if reviewed < report.decision_time:
        raise ValueError("review precedes intake")
    close = datetime.combine(report.decision_time.astimezone(ZoneInfo("Asia/Shanghai")).date(),
                             time(15), tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(UTC)
    waiting = reviewed < close
    value = {"format": "blocked-intake-operational-review.v1",
             "intake_reference": reference.model_dump(mode="json"), "reviewed_at": reviewed.isoformat(),
             "status": "WAITING_FOR_CLOSE" if waiting else "NOT_ASSESSABLE_INPUT_GAPS",
             "session_close": close.isoformat(), "blockers": content["blockers"],
             "p9_decision_produced": False, "p6_review_status": "UNASSESSED_P6_CLOCK_MISMATCH",
             "performance_assessed": False, "realized_pnl_cny": None, "portfolio_return": None,
             "actions": [], "fills": [], "actionable": False, "execution_authorized": False}
    payload = canonical_json_bytes(value)
    digest = hashlib.sha256(payload).hexdigest()
    folder = layout.reports/"intake-review"/f"review_id={digest}"
    text = ("# 盘后复盘准备\n\n状态: 等待收盘。" if waiting else
            "# 盘后输入运行复盘\n\n状态: 输入验收未通过, 没有可评估的决策。")
    text += "\n\n没有 P9 决策、成交或收益评估。原报告保持不变。\n\n阻塞项:\n\n"
    text += "\n".join(f"- `{code}`" for code in content["blockers"])+"\n"
    publish_immutable_bytes(root=layout.root, target=folder/"review.md", payload=text.encode())
    publish_immutable_bytes(root=layout.root, target=folder/"manifest.json", payload=payload)
    return {**value, "reference": {"path": (folder/"manifest.json").relative_to(layout.root).as_posix(), "sha256": digest},
            "report_path": str(folder/"review.md")}
