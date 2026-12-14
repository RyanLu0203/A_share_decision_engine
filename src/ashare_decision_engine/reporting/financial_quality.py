"""Chinese UTF-8 CSV, including rows with no decision and checks that could not be run."""

from __future__ import annotations

import csv
import io
from decimal import Decimal
from typing import Any

from ashare_decision_engine.reporting.observed_valuation import _display, _safe

_SCREEN = {"PASS": "通过", "FAIL": "未通过", "UNKNOWN": "待核实", "EXCLUDED": "不适用"}
_BOOL = {True: "是", False: "否", None: ""}
_CHECKS = {
    "cfo": "经营现金流为正",
    "accruals": "应计比率不超过同行P80",
    "leverage": "负债率不超过同行P80",
}
_RATIOS = {
    "roe": "平均权益口径ROE",
    "roic": "东财ROIC",
    "accruals": "应计比率",
    "leverage": "资产负债率",
    "margin_volatility": "三年净利率标准差",
    "gross_margin": "毛利率",
    "cash_conversion": "现金转化率",
    "cash_conversion_3y": "三年累计现金转化率",
}
_ISSUES = {
    "FINANCIAL": "金融业另评",
    "IDENTITY_CONFLICT": "主体冲突",
    "VALUATION_CONFLICT": "估值凭据冲突",
    "INVALID_DATE": "日期不合格",
    "MISSING": "缺表",
    "UNBALANCED": "资产负债表不平",
    "MISSING_INDUSTRY": "缺少有效行业",
    "INSUFFICIENT_PEERS": "同行不足10家",
    "UNAVAILABLE": "缺少指标",
    "NONPOSITIVE_CONSOLIDATED_PROFIT": "合并净利润非正",
    "NONPOSITIVE_PARENT_PROFIT": "归母利润非正",
    "NONPOSITIVE_PARENT_EQUITY": "归母权益非正",
    "NEGATIVE_LIABILITIES": "负债为负",
    "PROFIT_UP_CASH_DOWN": "利润增加但经营现金流下降",
}


def _reason(code: str) -> str:
    name, _, field = code.partition(".")
    return _ISSUES.get(name, name) + (" " + _RATIOS.get(field, field) if field else "")


def _amount(number: str | None) -> str:
    return "" if number is None else format(Decimal(number), ".2f")


def render_quality(report: dict[str, Any], digest: str) -> bytes:
    out = io.StringIO(newline="")
    write = csv.writer(out).writerow
    write(
        [
            "证券代码",
            "行业代码",
            "行业名称",
            "B/P前20%",
            "三项估值前20%",
            "三项质检",
            "合并与归母均盈利",
            "同行质量分(0-100)",
            "评分样本数",
            *_CHECKS.values(),
            "未通过项目",
            "证据与风险提示",
            *_RATIOS.values(),
            "应计P80",
            "应计样本数",
            "负债率P80",
            "负债率样本数",
            "经营现金流(元)",
            "合并净利润(元)",
            "归母净利润(元)",
            "财年截止",
            "行情日期",
            "采集完成(UTC)",
            "财务来源",
            "行业来源",
            "证据状态",
            "用途",
            "估值报告SHA-256",
            "质量凭据SHA-256",
            "质量报告SHA-256",
        ]
    )
    for row in report["rows"]:
        rank = row["valuation"] or {}
        metrics = row["metrics"]
        checks = row["checks"]
        write(
            [
                row["symbol"],
                _safe(row["industry"] or ""),
                _safe(row["industry_name"] or ""),
                _BOOL[rank.get("bp_selected")],
                _BOOL[rank.get("blend3_selected")],
                _SCREEN[row["screen"]],
                _BOOL[row["profitable"]],
                _amount(row["score"]),
                row["peers"]["score"],
                *(_BOOL[checks[k]] for k in _CHECKS),
                " / ".join(label for k, label in _CHECKS.items() if checks[k] is False),
                " / ".join(_reason(k) for k in row["issues"]),
                *(_display(metrics[k]) for k in _RATIOS),
                _display(row["p80"]["accruals"]),
                row["peers"]["accruals"],
                _display(row["p80"]["leverage"]),
                row["peers"]["leverage"],
                *(_amount(metrics[k]) for k in ("cfo", "net_profit", "parent_profit")),
                report["valuation_inputs"]["period_end"],
                report["trade_date"],
                report["available_at"],
                report["vendor"],
                "BaoStock CSRC" if row["industry"] else "",
                report["status"],
                "事后观察研究",
                report["valuation_sha256"],
                report["quality_receipt_sha256"],
                digest,
            ]
        )
    return out.getvalue().encode("utf-8-sig")
