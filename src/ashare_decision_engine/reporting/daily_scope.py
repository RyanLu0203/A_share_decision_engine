"""Readable coverage diagnostic, explicitly separate from a daily decision."""

# ruff: noqa: RUF001

from ashare_decision_engine.storage.daily_scope import DailyScopeAudit


def render_daily_scope_audit(audit: DailyScopeAudit) -> str:
    lines = [
        "# 每日输入范围预检",
        "",
        f"决策时钟：{audit.decision_time.isoformat()}",
        f"行情区间：{audit.market_start_date} 至 {audit.market_end_date}",
        "",
        "此文件是覆盖诊断，不是每日决策报告或正式验收。研究样本不代表完整证券范围。",
        "",
        "| 样本 | 已知开市日 | 三类行情共同覆盖 | 缺日行情 | 缺复权 | 缺指标 | 日历缺自然日 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in audit.dense_coverage:
        counts = (
            len(row.known_open_sessions),
            len(row.joint_observed_sessions),
            len(row.missing_bar_sessions),
            len(row.missing_factor_sessions),
            len(row.missing_indicator_sessions),
            len(row.calendar_missing_dates),
        )
        lines.append(f"| {row.symbol} | " + " | ".join(str(value) for value in counts) + " |")
    lines += [
        "",
        "缺失日期与逐来源哈希保存在同目录 report.json。开市日基准尚未按上市、停牌调整；"
        "日历缺失时，已知开市日数量也不完整。",
        "",
        "| 数据类 | 来源 | PIT 可用历史行数 | " + " | ".join(audit.symbols) + " |",
        "| --- | --- | ---: | " + " | ".join("---:" for _ in audit.symbols) + " |",
    ]
    for source in audit.datasets:
        by_symbol = {row.symbol: row.eligible_history_rows for row in source.symbols}
        counts_text = " | ".join(
            str(by_symbol[symbol]) if symbol in by_symbol else "全局/无来源"
            for symbol in audit.symbols
        )
        lines.append(
            f"| {source.dataset.value} | {source.state} | {source.eligible_history_rows} | {counts_text} |"
        )
    lines += [
        "",
        "Silver 行数是 PIT 可用历史记录数，不是当前有效值或财务指标完整性。"
        "市场行数仅统计固定样本和指定区间。零事件行不证明无事件；有事件行也不证明总体完整。"
        "本预检不授予来源验收、证券范围或事件总体完整性，也不写入决策、账户和水位。",
        "",
    ]
    return "\n".join(lines)
