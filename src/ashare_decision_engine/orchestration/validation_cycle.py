"""One foreground update. Settle actual intervening sessions, then seal current evidence once."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from ashare_decision_engine.backtest import validation_accounts as accounts
from ashare_decision_engine.backtest.validation_plan import VERSION
from ashare_decision_engine.backtest.validation_reconciliation import reconcile
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import (
    diagnosis_market,
    validation_inputs,
    validation_peers,
    validation_quotes,
)
from ashare_decision_engine.reporting import (
    diagnosis_workbench,
    validation_news,
)
from ashare_decision_engine.reporting import (
    validation_journal as journal,
)
from ashare_decision_engine.reporting.diagnosis_batch import within_run
from ashare_decision_engine.reporting.diagnosis_evidence import Row, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    require_sha256,
)
from ashare_decision_engine.storage.layout import LakeLayout

_REASONS = {
    "simulated settlement did not reconcile": "成交、费用或收盘权益未通过独立复核。仍保留上次结算。",
    "technical adjustment basis mismatch": "原始行情、复权价格或除权参考价不一致。本次信号暂不登记。",
    "technical evidence mismatch": "量价、均线或支撑压力区未通过独立复算。本次信号暂不登记。",
    "a fresh monthly public archive is required": "月度估值资料已过期。需要新一期公开月报。",
    "monthly C formation revised": "同一形成日的 C 组基础数据发生变化。保留原名单。",
    "stale workspace": "工作台行情日期早于现有记录。",
    "stale or mixed public panel": "工作台资料过期或行情日期不一致。",
    "missing index or calendar evidence": "中证全收益指数或交易日历尚未齐备。",
    "conflicting trading calendars": "两份交易日历不一致。",
    "CSI 800 TRI and exchange sessions disagree": "中证全收益指数尚未和交易日历对齐。",
    "public evidence leaves multiple possible R6 budgets": "现有市场数据仍可能对应多个 R6 仓位。暂不登记。",
    "prior R6 close revised or nonadjacent": "R6 指数历史值发生变动或交易日不连续。",
    "incomplete index warm-up": "指数历史不足。无法核对 R6 状态。",
    "previous close outside the verified window": "上次结算日已超出本次行情窗口。需要核对中间交易日。",
    "common evidence incomplete": "候选股的公共证据不完整。待补齐后重试。",
    "missing individual market evidence": "个股行情或研究资料尚未齐备。",
    "decision window already closed": "已超过下一交易日 09:15。跳过本次登记。",
    "too late to register a new prospective signal": "本次核验完成时已过截止时间。跳过登记。",
    "模拟需要 BaoStock、新浪与腾讯的原始行情": "未复权开盘价等资料尚未齐备。保留上次结算。",
    "除权标记、金额或日期未能交叉验证": "除权日期或金额未通过复核。",
    "changed validation history, scope or clock": "历史记录或登记时间未通过复核。",
}


def _reason(stage: str, error: Exception) -> str:
    # Only literal allowlisted messages are returned. Never surface response bodies or paths.
    return _REASONS.get(
        str(error),
        {
            "LOAD": "工作台数据或已有账本未通过核验。",
            "CLOSE": "开收盘价、权益或新闻凭证尚未通过核验。暂不结算。",
            "SIGNAL": "当日新信号的证据尚未齐备。已结算部分继续保留。",
        }[stage],
    )


def _sessions(trial: accounts.Trial, panel: diagnosis_market.Panel) -> list[str]:
    if not trial.day or trial.day not in panel.days[:-1]:
        raise ValueError("previous close outside the verified window")
    return panel.days[panel.days.index(trial.day) + 1 :]


def _settled(
    layout: LakeLayout,
    trial: accounts.Trial,
    panel: diagnosis_market.Panel,
    refs: Row,
    at: datetime,
) -> Row:
    sessions = _sessions(trial, panel)
    if (
        refs["panel"] != panel.digest
        or sorted(refs["quotes"]) != trial.required()
        or not datetime.fromisoformat(panel.observed) <= at <= datetime.now(UTC)
    ):
        raise ValueError("settlement scope differs")
    bars, quotes = validation_quotes.read(layout.reports, panel, refs["quotes"], sessions, at)
    if validation_news.eligible(layout, trial.pending, sessions[0], at) != refs["opinions"]:
        raise ValueError("missing or changed event cohort")
    news = validation_news.evidence(
        layout, trial.pending, sessions[0], at, refs["opinions"], trial.seen
    )
    return {
        "day": panel.day,
        "asOf": at.isoformat(),
        "from": trial.day,
        "sessions": sessions,
        "bars": bars,
        "sources": quotes,
        "news": news,
    }


def settle(
    layout: LakeLayout,
    seed: str,
    items: list[Row],
    panel: diagnosis_market.Panel,
    emit: Callable[[Row], None],
) -> Row:
    trial = accounts.replay(items)
    sessions = _sessions(trial, panel)
    quotes = validation_quotes.capture(layout.reports, panel, trial.required(), sessions, emit)
    at = datetime.now(UTC)
    refs = dict(
        panel=panel.digest,
        quotes=quotes,
        opinions=validation_news.eligible(layout, trial.pending, sessions[0], at),
    )
    payload = _settled(layout, trial, panel, refs, at)
    trial.accept("CLOSE", payload)
    reconcile(trial, [*items, dict(kind="CLOSE", data=payload)])
    return journal.append(layout.reports, seed, items, "CLOSE", refs, payload)


def verify(layout: LakeLayout, seed: str, items: list[Row]) -> accounts.Trial:
    """Rebuild every signal, opening, eligibility set and book using only archived sources."""
    if items != journal.load(layout.reports, seed):
        raise ValueError("unrecognized trial")
    trial = accounts.Trial()
    prior = None
    for item in items:
        refs, kind = item["inputs"], item["kind"]
        at = datetime.fromisoformat(item["asOf"])
        if kind == "SIGNAL":
            base = diagnosis_workbench.compose(layout, seed, refs["workspace"], verify=True)
            actual = validation_inputs.derive(layout, base, refs, prior, at)
            prior = actual
            del base
        else:
            panel = diagnosis_market.load_panel(layout.reports, refs["panel"])
            actual = _settled(layout, trial, panel, refs, at)
        if canonical_json_bytes(actual) != canonical_json_bytes(item["data"]):
            raise ValueError("validation replay differs")
        trial.accept(kind, actual)
    reconcile(trial, items)
    return trial


@within_run
def update(
    layout: LakeLayout, seed: str, workspace: str, *, network: bool, emit: Callable[[Row], None]
) -> Row:
    """Failures preserve the previous usable stage. No automatic parameter changes or AI calls."""
    require_sha256(seed, field_name="diagnosis seed")
    require_sha256(workspace, field_name="workspace")
    if network is not True:
        raise ValueError("opt in to public verification or use archived review")
    started = datetime.now(UTC)
    attempts: list[Row] = []
    stage = "LOAD"
    status = "UNCHANGED"
    changes = []
    error = None
    reason = None
    items: list[Row] = []
    day = None

    def note(r: Row) -> None:
        # Persist source identifiers and clocks, never individual news texts or raw responses.
        safe = {
            k: r[k]
            for k in ("stage", "provider", "day", "symbol", "receipt", "error", "endpoint")
            if k in r and isinstance(r[k], str)
        }
        if isinstance(r.get("source"), dict):
            safe["source"] = {
                k: v
                for k, v in r["source"].items()
                if k
                in ("provider", "day", "endpoint", "started", "observed", "error", "count", "ms")
            }
        attempts.append(safe)
        emit(r)

    try:
        items = journal.load(layout.reports, seed)
        base = diagnosis_workbench.compose(layout, seed, workspace)
        panel = diagnosis_market.load_panel(layout.reports, base["center"]["panel"])
        day = panel.day
        if items and items[-1]["data"]["day"] > day:
            raise ValueError("stale workspace")
        if items and items[-1]["data"]["day"] < day:
            stage = "CLOSE"
            entry = settle(layout, seed, items, panel, note)
            changes.append(entry["sha"])
            note(dict(stage="VALIDATION_CLOSE", day=day, receipt=entry["sha"]))
        if not items or items[-1]["kind"] != "SIGNAL":
            stage = "SIGNAL"
            refs = validation_inputs.acquire(layout, base, journal.previous_signal(items), note)
            signal = validation_inputs.register(layout, seed, items, base, refs)
            changes.append(signal["sha"])
            note(dict(stage="VALIDATION_SIGNAL", day=day, receipt=signal["sha"]))
        status = "UPDATED" if changes else "UNCHANGED"
    except Exception as exc:
        # Do not echo SDK URLs, query parameters, filenames or traces to the web interface.
        status = "PARTIAL" if changes else "BLOCKED"
        error = type(exc).__name__
        reason = _reason(stage, exc)
    peers: Row | None = None
    if not error and items and items[-1]["kind"] == "SIGNAL":
        # This ancillary, pre-outcome screen runs only after the signal is immutable.
        try:
            peer_id = validation_peers.acquire(layout, base, items[-1], note)
            peers = dict(status="CHECKED" if peer_id else "EXPIRED", receipt=peer_id)
        except Exception as exc:
            peers = dict(status="UNAVAILABLE", error=type(exc).__name__)
        note(dict(stage="VALIDATION_PEER_REVIEW", **peers))
    row = dict(
        version=VERSION,
        peerReview=peers,
        seed=seed,
        workspace=workspace,
        started=started.isoformat(),
        day=day,
        observed=datetime.now(UTC).isoformat(),
        status=status,
        stage=stage,
        error=error,
        reason=reason,
        current=items[-1]["sha"] if items else None,
        changes=changes,
        sources=attempts,
        **PERMISSIONS,
    )
    key = save_receipt(layout.reports, journal.RUNS + "/" + seed, row).stem
    return {**row, "sha": key}
