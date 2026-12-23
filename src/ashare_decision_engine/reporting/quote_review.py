"""Readable companion for a verified, research-only public EOD receipt."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers.public_quotes import DOCUMENTATION
from ashare_decision_engine.data.quote_review import FIELDS

_NAMES = {
    "baostock": "BaoStock",
    "eastmoney": "东方财富",
    "tencent": "腾讯证券",
    "sina": "新浪财经",
}
_LABELS = dict(
    zip(
        FIELDS,
        (
            "开盘价 · 元",
            "最高价 · 元",
            "最低价 · 元",
            "收盘价 · 元",
            "成交量 · 股",
            "成交额 · 元",
        ),
        strict=True,
    )
)
_STATES = {
    "RECONCILED": "六项数据均有至少两个来源在容差内相符",
    "DEGRADED": "数据齐全。部分字段只有单一来源",
    "PARTIAL": "缺少部分字段",
    "CONFLICT": "存在来源冲突。已撤下有争议的数据",
    "UNAVAILABLE": "没有可用报价",
}
_ERROR = {
    "MISSING_DEPENDENCY": "缺少依赖",
    "START_FAILED": "启动失败",
    "NO_RECORD": "查无对应明细",
    "FETCH_FAILED": "未取得有效行情",
    "INVALID_RESPONSE": "响应格式异常",
    "INVALID_VALUES": "字段校验失败",
    "WORKER_EXIT": "采集进程异常退出",
    "TIMEOUT": "超时",
}


def _time(value: str) -> str:
    return (
        datetime.fromisoformat(value)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .isoformat(sep=" ", timespec="milliseconds")
    )


def render_review(report: dict[str, Any], sha: str) -> str:
    preview = report["preview_provider"]
    lines = [
        f"# {report['symbol']} · {report['trade_date']} 未复权日行情",
        "",
        f"**{_STATES[report['status']]}**。仅供研究。结果不进入仓位决策。",
        "",
        f"首个有效来源为{_NAMES[preview]}。" if preview else "本次没有有效的快速预览。",
        f"核对完成于 {_time(report['decision_time'])}。采集时间不代表历史可得时间。",
        "",
        "## 数据来源",
        "",
        "| 来源 | 接口 | 收到结果 · 上海时间 | 耗时 | 结果 |",
        "|---|---|---|---:|---|",
    ]
    for row in report["attempts"]:
        p = row["provider"]
        url = DOCUMENTATION.get(p, row["endpoint"])
        outcome = _ERROR[row["error"]] if row["error"] else "通过字段校验"
        lines.append(
            f"| [{_NAMES[p]}]({url}) | `{row['endpoint']}` | {_time(row['observed_at'])} "
            f"| {row['elapsed_ms']} ms | {outcome} |"
        )
    lines += [
        "",
        "## 逐项核对",
        "",
        "| 指标 | 采用值 | 采用来源 | 相符来源 | 相比首次预览 |",
        "|---|---:|---|---|---|",
    ]
    for key in FIELDS:
        selected = report["fields"].get(key)
        if selected is None:
            issue = "缺少数据" if key in report["missing"] else "冲突隔离"
            lines.append(f"| {_LABELS[key]} | — | — | — | {issue} |")
            continue
        matched = "、".join(_NAMES[p] for p in selected["support"])
        change = "沿用"
        if key in report["filled"]:
            change = "补全"
        elif key in report["replaced"]:
            change = "改用优先来源"
        lines.append(
            f"| {_LABELS[key]} | {selected['value']} | {_NAMES[selected['provider']]} "
            f"| {matched} | {change} |"
        )
    for key, values in report["conflicts"].items():
        differences = "、".join(f"{_NAMES[p]}为 {v}" for p, v in values.items())
        lines += ["", f"**{_LABELS[key]}存在冲突**。{differences}。"]
    lines += [
        "",
        f"规则版本 `{report['policy']}` · [查看原始核对记录]({sha}.json)",
        "",
        f"离线核验可运行 `uv run --no-sync ashare-decision intake replay-quote {sha}`。",
        "",
    ]
    return "\n".join(lines)
