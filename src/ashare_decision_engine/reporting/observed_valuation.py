"""A UTF-8 display copy of the complete, hashed research report."""

from __future__ import annotations

import csv
import io
from decimal import Decimal
from typing import Any

_EXCLUSIONS = {
    "MISSING_INDUSTRY": "缺少可用行业",
    "EXCLUDED_INDUSTRY": "金融行业",
    "INCOMPLETE_FY_FACTORS": "年报或市值不满足条件",
    "INSUFFICIENT_PEERS": "同行不足10家",
}
_EVIDENCE = {
    "MISSING": "未取得",
    "FINANCIAL_STATEMENT": "金融企业专用报表",
    "IDENTITY_CONFLICT": "主体不一致",
    "CONFLICT": "金额冲突",
    "UNCONFIRMED_DETAIL_DATE": "披露或更新日期不合格",
    "SAME_VENDOR_MATCH": "同源两表一致",
    "DETAIL_ONLY": "仅明细",
    "SUMMARY_ONLY": "仅汇总",
}


def _safe(text: str) -> str:
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def _display(number: str | None) -> str:
    return "" if number is None else format(Decimal(number), ".8f")


def _order(row: dict[str, Any]) -> tuple[bool, str, int, str]:
    obs = row["observation"]
    return (
        row["ranking"] is None,
        obs["industry"] or "",
        (row["ranking"] or {}).get("blend3_position", 0),
        obs["symbol"],
    )


def render_observed(report: dict[str, Any], digest: str) -> bytes:
    out = io.StringIO(newline="")
    write = csv.writer(out).writerow
    write(
        [
            "证券代码",
            "行业代码",
            "行业名称",
            "同行数量",
            "B/P 名次",
            "三项等权名次",
            "B/P 前20%",
            "三项前20%",
            "B/P",
            "E/P",
            "经营现金流/市值",
            "三项等权分数",
            "未排名原因",
            "总市值 (元)",
            "归母权益 (元)",
            "归母净利润 (元)",
            "经营现金净额 (元)",
            "权益核对",
            "盈利核对",
            "现金流核对",
            "市值来源",
            "财务来源",
            "行业来源",
            "行情日期",
            "行业更新日",
            "财年截止",
            "采集完成 (UTC)",
            "市场收据状态",
            "用途",
            "报告 SHA-256",
        ]
    )
    public = report["public_inputs"]
    for row in sorted(report["rows"], key=_order):
        obs, factors, evidence = row["observation"], row["factors"], row["evidence"]
        industry = evidence["industry"] or {}
        annual = evidence["annual"]
        rank = row["ranking"] or {}
        sources = sorted({f["provider"] for f in annual.values() if f["provider"]})
        write(
            [
                obs["symbol"],
                obs["industry"],
                _safe(industry.get("name", "")),
                rank.get("peers"),
                rank.get("bp_position"),
                rank.get("blend3_position"),
                *[
                    ("是" if rank[k] else "否") if rank else ""
                    for k in ("bp_selected", "blend3_selected")
                ],
                *[_display(factors[k]) for k in ("bp", "ep", "cfo_p")],
                _display(rank.get("blend3")),
                "、".join(_EXCLUSIONS[k] for k in row["exclusions"]),
                *[obs[k] for k in ("market_cap", "equity", "profit", "cfo")],
                *[_EVIDENCE[annual[k]["status"]] for k in ("equity", "profit", "cfo")],
                evidence.get("total_market_cap_cny", {}).get("provider"),
                " | ".join(sources),
                industry.get("provider"),
                report["trade_date"],
                industry.get("update_date"),
                public["period_end"],
                public["available_at"],
                report["market"]["status"],
                "补采研究 · 禁止回填为历史信号",
                digest,
            ]
        )
    return out.getvalue().encode("utf-8-sig")
