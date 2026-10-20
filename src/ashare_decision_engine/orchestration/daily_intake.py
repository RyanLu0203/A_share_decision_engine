"""Concrete daily input preparation, including honest blocked research reports.

A partial intake is deliberately distinct from the closed eleven-source P3
snapshot and from a successful P9 decision. All source pins are replayed; only
the complete closure can call the existing P3 factory.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.config import ProjectSettings, settings_sha256
from ashare_decision_engine.data.decision_snapshot import P3_DECISION_INPUT_DATASETS
from ashare_decision_engine.orchestration.contracts import (
    DailyRunMode,
    DailyStage,
    DailyStageSummary,
    FailureCategory,
    StageStatus,
    canonical_model_bytes,
)
from ashare_decision_engine.reporting.daily import (
    build_failure_report,
    render_daily_report_markdown,
)
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc,
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
)
from ashare_decision_engine.storage.decision_snapshot import (
    DecisionProjectionProfile,
    DecisionSnapshotSource,
    build_decision_input_snapshot,
    inspect_decision_input_source,
    write_decision_input_snapshot,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


def _stages() -> tuple[DailyStageSummary, ...]:
    values = []
    for stage in DailyStage:
        if stage is DailyStage.NORMALIZE_AND_VALIDATE:
            status, attempt, failure = StageStatus.FAILED, 1, FailureCategory.CRITICAL_INPUT
        elif stage is DailyStage.PUBLISH_REPORT:
            status, attempt, failure = StageStatus.SUCCESS, 1, FailureCategory.NONE
        elif stage in {DailyStage.EOD_INGEST, DailyStage.DECISION_REVIEW}:
            status, attempt, failure = StageStatus.DEFERRED, 0, FailureCategory.NONE
        else:
            status, attempt, failure = StageStatus.BLOCKED, 0, FailureCategory.CRITICAL_INPUT
        values.append(DailyStageSummary(stage=stage, status=status, attempt_count=attempt, failure_category=failure))
    return tuple(values)


def prepare_daily_inputs(
    *, layout: LakeLayout, settings: ProjectSettings, sources: tuple[DecisionSnapshotSource, ...],
    expected_universe_reference: ManifestRef | None, profile: DecisionProjectionProfile,
    decision_time: datetime, code_version: str, paper_account_reference: ManifestRef | None = None,
) -> dict[str, Any]:
    cutoff = aware_utc(decision_time, field_name="decision_time")
    now = datetime.now(UTC)
    if cutoff > now:
        raise ValueError("cannot publish a future daily intake as an observed result")
    local_day = cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
    if profile.market_end_date > local_day or profile.symbol_history_end_date > local_day:
        raise ValueError("projection history cannot extend beyond the intake cutoff")
    if len({source.dataset for source in sources}) != len(sources):
        raise ValueError("intake sources must be unique by dataset")
    if any(source.dataset not in P3_DECISION_INPUT_DATASETS for source in sources):
        raise ValueError("intake source lies outside P3")
    layout.ensure()
    inspected = []
    blockers = []
    missing = sorted(set(P3_DECISION_INPUT_DATASETS)-{source.dataset for source in sources})
    for dataset in missing:
        blockers.append(f"MISSING_{dataset.value.upper()}")
    for source in sorted(sources, key=lambda item: item.dataset.value):
        checked = inspect_decision_input_source(layout=layout, source=source, decision_time=cutoff)
        value = {**asdict(checked), "dataset": checked.dataset.value,
                 "reference": checked.reference.model_dump(mode="json"),
                 "min_date": None if checked.min_date is None else checked.min_date.isoformat(),
                 "max_date": None if checked.max_date is None else checked.max_date.isoformat(),
                 "created_at": checked.created_at.isoformat(), "quality_status": checked.quality_status.value}
        inspected.append(value)
        if source.dataset.value in {"daily_bar", "daily_indicator", "adjustment_factor", "trading_calendar"} and (
            checked.max_date is None or checked.max_date < profile.market_end_date
        ):
            blockers.append(f"STALE_{source.dataset.value.upper()}")
    if expected_universe_reference is None:
        blockers.append("MISSING_EXPECTED_UNIVERSE")
    account = None
    if paper_account_reference is not None:
        account = load_virtual_account(layout, paper_account_reference)
        if datetime.fromisoformat(account["inception_at"]) > cutoff:
            raise ValueError("virtual account was created after the intake cutoff")
    snapshot_reference = None
    if not blockers:
        assert expected_universe_reference is not None
        snapshot = build_decision_input_snapshot(layout=layout, sources=sources,
            expected_universe_reference=expected_universe_reference, decision_time=cutoff, created_at=now,
            profile=profile, code_version=code_version, config_version=f"project-settings.v{settings.schema_version}",
            config_sha256=settings_sha256(settings))
        snapshot_reference = write_decision_input_snapshot(layout, snapshot).reference.model_dump(mode="json")
    content = {"format": "daily-input-preparation.v1", "decision_time": cutoff.isoformat(),
               "config_sha256": settings_sha256(settings), "code_version": code_version,
               "profile": {key: value.isoformat() if hasattr(value, "isoformat") else value for key, value in asdict(profile).items()},
               "sources": inspected, "missing_datasets": [item.value for item in missing],
               "blockers": sorted(blockers), "status": "BLOCKED" if blockers else "P3_PREPARED",
               "decision_snapshot_reference": snapshot_reference,
               "paper_account_reference": None if paper_account_reference is None else paper_account_reference.model_dump(mode="json"),
               "expected_universe_reference": None if expected_universe_reference is None else expected_universe_reference.model_dump(mode="json"),
               "actionable": False, "execution_authorized": False}
    payload = canonical_json_bytes(content)
    identity = hashlib.sha256(payload).hexdigest()
    folder = layout.reports / "daily-intake" / f"intake_id={identity}"
    manifest_path = folder / "manifest.json"
    if blockers:
        report = build_failure_report(run_id=identity, decision_time=cutoff,
            mode=DailyRunMode.HISTORICAL_DRY_RUN, stages=_stages(), failure_category=FailureCategory.CRITICAL_INPUT,
            warnings=tuple(sorted(set(blockers) | {"INPUT_PREPARATION_ONLY_NO_P9_DECISION_RUN"})))
        markdown = ("# 每日决策输入验收报告: 阻塞\n\n"
                    "这是输入准备阶段的停止报告, 尚未产生 P3 完整快照或 P9 决策。\n\n"
                    + ("模拟账户: 初始现金 100,000 元, 空仓; 无真实交易、无收益评估。\n\n" if account else "")
                    + "缺口:\n\n" + "\n".join(f"- `{code}`" for code in sorted(blockers)) + "\n\n").encode() + render_daily_report_markdown(report)
        publish_immutable_bytes(root=layout.root, target=folder/"report.json", payload=canonical_model_bytes(report))
        publish_immutable_bytes(root=layout.root, target=folder/"report.md", payload=markdown)
    publish_immutable_bytes(root=layout.root, target=manifest_path, payload=payload)
    return {**content, "intake_id": identity, "reference": {"path": manifest_path.relative_to(layout.root).as_posix(), "sha256": identity},
            "report_path": str(folder/"report.md") if blockers else None}


def create_virtual_account(layout: LakeLayout) -> ManifestRef:
    """Initialize only the user-selected 100k cash account, at the actual clock.

    This is an inception record, not a backdated 15:00 P8 mark or invented NAV
    history. The first legitimate close can be marked by a later paper workflow.
    """
    layout.ensure()
    pointer = layout.root / "state" / "virtual-account.json"
    if pointer.exists():
        _, raw = read_regular_file_without_symlinks(pointer)
        reference = ManifestRef.model_validate_json(raw)
        load_virtual_account(layout, reference)
        return reference
    value = {"format": "virtual-paper-account.v1", "portfolio_id": "virtual-cash-100k.v1",
             "inception_at": datetime.now(UTC).isoformat(), "currency": "CNY", "cash_cny": "100000",
             "holdings": [], "user_selected_initial_state": True, "real_account": False,
             "nav_history": [], "execution_authorized": False}
    raw = canonical_json_bytes(value)
    digest = hashlib.sha256(raw).hexdigest()
    target = layout.root/"portfolios"/f"source_sha256={digest}"/"inception.json"
    publish_immutable_bytes(root=layout.root, target=target, payload=raw)
    ref = ManifestRef(path=target.relative_to(layout.root).as_posix(), sha256=digest)
    publish_immutable_bytes(root=layout.root, target=pointer, payload=canonical_model_bytes(ref))
    return ref


def load_virtual_account(layout: LakeLayout, reference: ManifestRef) -> dict[str, Any]:
    target = layout.root/reference.path
    if reference.path != f"portfolios/source_sha256={reference.sha256}/inception.json":
        raise ValueError("invalid virtual account path")
    _, raw = read_regular_file_without_symlinks(target)
    value = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != reference.sha256 or canonical_json_bytes(value) != raw
        or set(value) != {"format", "portfolio_id", "inception_at", "currency", "cash_cny", "holdings",
                          "user_selected_initial_state", "real_account", "nav_history", "execution_authorized"}
        or value.get("format") != "virtual-paper-account.v1" or value.get("cash_cny") != "100000"
        or value.get("currency") != "CNY" or value.get("portfolio_id") != "virtual-cash-100k.v1"
        or value.get("user_selected_initial_state") is not True
        or value.get("real_account") is not False or value.get("execution_authorized") is not False
        or value.get("holdings") != [] or value.get("nav_history") != []
        or aware_utc(datetime.fromisoformat(value["inception_at"]), field_name="inception_at") > datetime.now(UTC)):
        raise ValueError("virtual account inception failed replay")
    return dict(value)
