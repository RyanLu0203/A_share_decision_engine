"""Offline Chinese reports for validated research receipts. No raw request payloads."""

# ruff: noqa: RUF001

from __future__ import annotations

import csv
import re
from datetime import date, datetime, timedelta
from html import escape
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers import (
    monthly_indicators,
    monthly_valuation,
    public_activity,
    public_disclosures,
    public_quotes,
    public_rates,
    public_universe,
    public_valuation,
)

_ENDPOINTS = (
    public_quotes.ENDPOINTS
    | public_rates.ENDPOINTS
    | public_disclosures.ENDPOINTS
    | public_valuation.ENDPOINTS
    | public_activity.ENDPOINTS
    | public_universe.ENDPOINTS
    | public_universe.CALENDAR_ENDPOINTS
    | monthly_indicators.ENDPOINTS
    | monthly_valuation.ENDPOINTS
)
_SOURCES = {
    "baostock": "BaoStock 行情",
    "tencent": "腾讯证券",
    "eastmoney": "东方财富行情",
    "sina": "新浪财经",
    "baostock_valuation": "BaoStock 估值",
    "eastmoney_valuation": "东方财富估值",
    "eastmoney_flow": "东方财富资金流",
    "cninfo": "巨潮资讯",
    "sse_margin": "上交所两融",
    "szse_margin": "深交所两融",
    "chinabond": "中债国债曲线",
    "us_treasury": "美国财政部",
    "baostock_market": "BaoStock 交易状态",
    "baostock_calendar": "BaoStock 日历",
    "szse_calendar": "深交所日历",
    "tushare_basic": "Tushare 日指标",
    "eastmoney_basic": "东方财富日指标",
}
_STATUS = {
    "COMPLETE": "计划内请求和字段齐全",
    "PARTIAL": "部分请求或字段缺失",
    "CONFLICT": "来源存在分歧",
    "UNAVAILABLE": "未取得可用结果",
}
_ERRORS = {
    "MISSING_DEPENDENCY": "缺少依赖",
    "START_FAILED": "启动失败",
    "NO_RECORD": "查无对应明细",
    "FETCH_FAILED": "获取失败",
    "INVALID_RESPONSE": "响应格式异常",
    "INVALID_VALUES": "字段校验失败",
    "TIMEOUT": "超时",
    "WORKER_EXIT": "采集进程异常退出",
    "MISSING_CREDENTIAL": "无可用凭据",
}
_GROUPS = {
    "quotes": "行情",
    "valuation": "估值",
    "margin": "两融",
    "order_flow": "资金流",
    "cn_rates": "中国国债",
    "us_rates": "美国国债",
    "disclosures": "公告",
}
_LABELS = {
    "open_cny": "开盘价 · 元",
    "high_cny": "最高价 · 元",
    "low_cny": "最低价 · 元",
    "close_cny": "收盘价 · 元",
    "volume_shares": "成交量 · 股",
    "amount_cny": "成交额 · 元",
    "turnover_pct": "换手率 · %",
    "pe_ttm": "市盈率 TTM · 倍",
    "pb_mrq": "市净率 MRQ · 倍",
    "pb": "Tushare 市净率 · 倍",
    "ps_ttm": "市销率 TTM · 倍",
    "total_market_cap_cny": "总市值 · 元",
    "financing_buy_cny": "融资买入额 · 元",
    "financing_repaid_cny": "融资偿还额 · 元",
    "financing_balance_cny": "融资余额 · 元",
    "short_sale_shares": "融券卖出量 · 股",
    "main_net_cny": "主力净流入 · 元",
    "small_net_cny": "小单净流入 · 元",
    "medium_net_cny": "中单净流入 · 元",
    "large_net_cny": "大单净流入 · 元",
    "xl_net_cny": "超大单净流入 · 元",
    "cn_1y_pct": "中国国债 1 年 · %",
    "cn_10y_pct": "中国国债 10 年 · %",
    "us_2y_pct": "美国国债 2 年 · %",
    "us_10y_pct": "美国国债 10 年 · %",
    "disclosures": "公告索引",
}
_INDICATORS = (
    "close_cny",
    "turnover_pct",
    "pe_ttm",
    "pb_mrq",
    "pb",
    "ps_ttm",
    "total_market_cap_cny",
)
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _time(stamp: str) -> str:
    dt = datetime.fromisoformat(stamp)
    if dt.utcoffset() is None:
        raise ValueError("missing research timestamp offset")
    return dt.astimezone(_SHANGHAI).isoformat(sep=" ", timespec="milliseconds")


def _plain(value: str) -> str:
    if not value.replace("\u3000", " ").isprintable():
        raise ValueError("non-printable research text")
    return re.sub(r"([\\`*_|\[\]])", r"\\\1", escape(value, quote=False))


def _source(provider: str) -> str:
    return _SOURCES.get(provider, "未识别来源")


def _attempts(report: dict[str, Any]) -> list[str]:
    lines = [
        "## 来源与耗时",
        "",
        "按收到结果的顺序列出。先返回的预览仍需核对。",
        "",
        "| 来源 | 公开接口 | 收到结果 · 上海时间 | 耗时 | 结果 |",
        "|---|---|---|---:|---|",
    ]
    for row in report["attempts"]:
        key, error = row["provider"], row["error"]
        endpoint = _ENDPOINTS.get(key)
        if (
            key == "sina"
            and endpoint
            and re.fullmatch(r"[0-9]{6}\.(SH|SZ)", report.get("symbol", ""))
        ):
            symbol = report["symbol"]
            endpoint = endpoint.format(symbol=symbol[-2:].lower() + symbol[:6])
        public = f"`{endpoint}`" if endpoint and row["endpoint"] == endpoint else "地址未核验"
        outcome = _ERRORS.get(error, "请求失败") if error else "取得观测"
        lines.append(
            f"| {_source(key)} | {public} | {_time(row['observed_at'])} | {int(row['elapsed_ms'])} ms | {outcome} |"
        )
    if report.get("cninfo_identity_endpoint") == public_disclosures.IDENTITY_URL:
        lines += ["", f"巨潮资讯先通过 `{public_disclosures.IDENTITY_URL}` 核对发行人。"]
    return lines


def _stock(report: dict[str, Any]) -> list[str]:
    fields, conflicts = report["fields"], report["conflicts"]
    lines = ["## 个股数据与宏观背景", ""]
    previews = "、".join(
        f"{_GROUPS.get(group, _plain(group))}取自{_source(provider)}"
        for group, provider in sorted(report["previews"].items())
    )
    lines += [
        f"首次预览中，{previews}。" if previews else "本次没有有效预览。",
        f"未复权行情核对状态为 `{_plain(report['quote_status'])}`。相符来源仅有一家时，仍属单源观测。",
        "",
        "| 指标 | 采用值 | 采用来源 | 相符来源 | 相比预览 |",
        "|---|---:|---|---|---|",
    ]
    keys = set(fields) | set(report["missing"]) | set(conflicts) | set(report["withheld"])
    for key in [name for name in _LABELS if name in keys] + sorted(keys - _LABELS.keys()):
        label = _LABELS.get(key, _plain(key))
        if key in conflicts or key in report["withheld"]:
            lines.append(f"| {label} | — | — | — | 已隔离 |")
        elif key not in fields:
            lines.append(f"| {label} | — | — | — | 缺失 |")
        else:
            item = fields[key]
            support = "、".join(_source(p) for p in item["support"]) or "—"
            change = "沿用"
            if key in report["filled"]:
                change = "补全"
            elif key in report["replaced"]:
                change = "改用优先来源"
            lines.append(
                f"| {label} | {_plain(item['value'])} | {_source(item['provider'])} | {support} | {change} |"
            )
    for key, values in sorted(conflicts.items()):
        details = "、".join(f"{_source(p)}为 {_plain(v)}" for p, v in sorted(values.items()))
        lines += ["", f"**{_LABELS.get(key, _plain(key))}发生冲突**。{details}。"]
    lines += [
        "",
        "估值倍数沿用供应商口径，TTM 指过去十二个月，MRQ 指最近报告季度。订单规模分类的资金流不能识别投资者身份。",
        "中美国债收益率分别按当地日期列示。两条曲线独立观察，同日美债数据在 A 股收盘时尚不可用。",
    ]
    day = date.fromisoformat(report["trade_date"])
    if report["symbol"].endswith(".SZ"):
        lines.append("深交所两融表以亿元和万股展示。转回元和股后仍受原表舍入精度限制。")
    lines += ["", f"## 巨潮资讯公告 · {day - timedelta(days=6)} 至 {day}", ""]
    if _time(report["started_at"])[:10] == day.isoformat():
        lines += ["上海当日尚未结束，已排除当日公告，本次窗口不完整。", ""]
    disclosures = report["disclosures"]
    if disclosures is None:
        lines.append("未取得有效公告索引，无法判断是否有公告。")
    elif not disclosures:
        lines.append("巨潮资讯在已结束的查询日内未返回公告。")
    else:
        lines += [f"共 {len(disclosures)} 条公告索引，仅核对元数据，未下载或解析 PDF。", ""]
        for row in disclosures:
            published, identifier = date.fromisoformat(row["day"]), row["id"]
            url = f"https://static.cninfo.com.cn/finalpage/{published}/{identifier}.PDF"
            if not re.fullmatch(r"[0-9]{6,20}", identifier) or row["url"] != url:
                raise ValueError("unverified disclosure reference")
            lines.append(f"- {published} · [{_plain(row['title'])}]({url})")
    return lines


def _month(report: dict[str, Any], sha: str) -> list[str]:
    lines = ["## 月末交易范围", ""]
    day = date.fromisoformat(report["trade_date"]) if report["trade_date"] else None
    if report["calendar_conflicts"]:
        differences = "、".join(_plain(item) for item in report["calendar_conflicts"])
        lines.append(f"交易日历存在冲突，涉及 {differences}。")
    if day and not report["calendar_conflicts"]:
        lines.append(f"月末交易日为 {day}。")
    else:
        lines.append("未能确认月末交易日。")
    if report["coverage"]:
        lines += ["", "| 板块 | 在交易 | 停牌 |", "|---|---:|---:|"]
        for board, label in (("main", "沪深主板"), ("chiNext", "创业板"), ("star", "科创板")):
            counts = report["coverage"][board]
            lines.append(f"| {label} | {int(counts['trading'])} | {int(counts['suspended'])} |")
        lines += ["", "交易状态来自 BaoStock。日历核对无法证明单股可成交或历史证券范围完整。"]
    else:
        lines.append("未取得可用的板块交易状态，股票数量未知。")
    board_list = report["main_board"]
    if board_list:
        counts_text = "、".join(
            f"{_LABELS[field].split(' · ')[0]} {sum(field in report['indicators'].get(s, {}) for s in board_list)} 只"
            for field in _INDICATORS
            if report["with_tushare"] or field not in {"pb", "turnover_pct"}
        )
        lines += [
            "",
            f"[下载沪深主板在交易股票 CSV]({sha}.csv) · {len(board_list)} 只，按证券代码排序。",
            "",
            f"主板可用字段覆盖情况为{counts_text}。统计已排除缺项和冲突。",
            "主板清单尚未筛除风险警示股或核对账户权限、最小买入单位与预算。",
        ]
    lines += ["", "## 月末日指标", ""]
    if report["with_tushare"]:
        lines.append("已启用 Tushare 补充查询，可用范围取决于账户权限与接口响应。")
    else:
        lines.append("默认查询东方财富。未启用 Tushare，换手率与 Tushare 市净率留空。")
    if report["coverage"] and report["indicator_coverage"]:
        lines += [
            "按证券代码与当日在交易的沪深 A 股核对，包含主板、创业板和科创板。",
            "",
            "| 日指标来源 | 返回股票 | 清单中缺少指标 | 清单外记录 |",
            "|---|---:|---:|---:|",
        ]
        for provider, counts in sorted(report["indicator_coverage"].items()):
            lines.append(
                f"| {_source(provider)} | {int(counts['rows'])} | {int(counts['missing'])} | {int(counts['extra'])} |"
            )
        conflicts = report["indicator_conflicts"]
        compared = sum(bool(c["rows"]) for c in report["indicator_coverage"].values()) > 1
        lines += [
            "",
            f"合并去重后，缺少 {len(report['missing_indicators'])} 只，清单外有 {len(report['extra_indicators'])} 只。",
            f"共 {len(conflicts)} 只股票存在分歧，涉及 {sum(map(len, conflicts.values()))} 项指标。"
            if compared
            else "可用估值来源不足两家，无法交叉验证估值数值。",
        ]
        flags: dict[str, str] = next(
            (a["values"] for a in report["attempts"] if a["provider"] == "baostock_market"), {}
        )
        if report["extra_indicators"] and flags:
            suspended = sum(flags.get(s) == "0" for s in report["extra_indicators"])
            lines.append(
                f"清单外记录中，{suspended} 只在 BaoStock 标为停牌。清单外记录均未进入 CSV。"
            )
        absent = report["indicator_missing_fields"]
        if absent:
            counts_text = "、".join(
                f"{_LABELS[name].split(' · ')[0]} {int(absent[name])} 只"
                for name in _INDICATORS
                if name in absent
            )
            lines.append(f"沪深在交易股票的缺项统计为{counts_text}，不含冲突。")
    else:
        lines.append("没有足够数据核对日指标覆盖范围。")
    lines.append(
        "CSV 按字段列出来源，缺失及冲突项留空。收盘价和总市值用元，换手率用百分数。"
        "东方财富最近季度市净率 `pb_mrq` 与 Tushare 市净率 `pb` 分列，估值倍数沿用各自口径。"
    )
    return lines


def render_research(report: dict[str, Any], sha: str) -> str:
    """Render one verified stock or month receipt. Never print transport messages."""
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("invalid research digest")
    if report["kind"] == "stock":
        title = f"{_plain(report['symbol'])} · {report['trade_date']} 个股研究"
        body = _stock(report)
    elif report["kind"] == "month":
        title = f"{_plain(report['month'])} 月末主板研究"
        body = _month(report, sha)
    else:
        raise ValueError("unsupported research report")
    status = report["status"]
    return "\n".join(
        [
            f"# {title}",
            "",
            f"**{_STATUS[status]}** · `{status}`。仅供研究，未获 P2 数据验收或策略使用授权。",
            f"上海时间 {_time(report['started_at'])} 开始采集，{_time(report['decision_time'])} 完成核对。",
            "请求完成不保证多源一致。采集时间不能证明数据在历史决策时点已经公布。",
            "",
            *body,
            "",
            *_attempts(report),
            "",
            f"规则版本 `{_plain(report['policy'])}` · [查看核对记录]({sha}.json)",
            "",
            f"离线复核可运行 `uv run --no-sync ashare-decision intake replay-research {sha}`。",
            "",
        ]
    )


def render_month_csv(report: dict[str, Any]) -> str:
    """Export only trading main-board rows, preserving exact decimal strings and gaps."""
    if report["kind"] != "month":
        raise ValueError("expected a monthly research report")
    out = StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    columns = [item for name in _INDICATORS for item in (name, name + "_provider")]
    writer.writerow(("trade_date", "symbol", "universe_provider", *columns))
    if not report["main_board"]:
        return out.getvalue()
    day = date.fromisoformat(report["trade_date"])
    providers = {"eastmoney_basic"}
    if report["with_tushare"]:
        providers.add("tushare_basic")
    for symbol in report["main_board"]:
        if not re.fullmatch(r"(?:60[0-9]{4}\.SH|00[0-9]{4}\.SZ)", symbol):
            raise ValueError("invalid main-board symbol")
        fields = report["indicators"].get(symbol, {})
        sources = report["indicator_sources"].get(symbol, {})
        conflicts = report["indicator_conflicts"].get(symbol, {})
        cells: list[str] = []
        for name in _INDICATORS:
            if name not in fields or name in conflicts:
                cells.extend(("", ""))
                continue
            value, provider = fields[name], sources.get(name)
            if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
                raise ValueError("invalid CSV indicator")
            if provider not in providers:
                raise ValueError("unauthorized or missing indicator source")
            cells.extend((value, provider))
        writer.writerow((day, symbol, "baostock_market", *cells))
    return out.getvalue()
