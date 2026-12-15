"""Check cumulative values against explicit issuer table layouts, preserving cell boundaries."""
# ruff: noqa: RUF001

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Any

type Row = dict[str, Any]

_CHANGE = "比上年同期增减变动幅度(%)"
_TABLES = {
    f"币种:人民币项目本报告期本报告期{_CHANGE}年初至报告期末年初至报告期末{_CHANGE}": (4, False),
    (
        f"币种:人民币项目本报告期上年同期本报告期{_CHANGE}"
        f"年初至报告期末上年同期年初至报告期末{_CHANGE}"
        "调整前调整后调整后调整前调整后调整后"
    ): (8, False),
    "项目本报告期本报告期比上年同期增减年初至报告期末年初至报告期末比上年同期增减": (4, True),
}
_SCALE = {"元": 1, "千元": 1000, "万元": 10000}
_AMOUNT = re.compile(r"-?(?:[0-9]{1,3}(?:,[0-9]{3}){1,5}|[0-9]{1,18})(?:\.[0-9]{1,2})?")
_RATE = re.compile(r"-?[0-9]{1,6}(?:\.[0-9]{1,2})?")
_LABELS = {
    "revenue": "营业收入",
    "profit": "归属于上市公司股东的净利润",
    "adjusted": "归属于上市公司股东的扣除非经常性损益的净利润",
    "cfo": "经营活动产生的现金流量净额",
}


def _column(values: list[str], width: int, percent: bool, scale: int) -> tuple[str, str] | None:
    """Current YTD starts the second block. Never use a prior, restated or growth cell."""
    middle = width // 2
    if len(values) != width:
        return None
    for i, token in enumerate(values):
        if token == "不适用" and i != middle:
            continue
        if i in (middle - 1, width - 1):
            if token.endswith("%") != percent or not _RATE.fullmatch(token.removesuffix("%")):
                return None
        elif not _AMOUNT.fullmatch(token):
            return None
    amount = Decimal(values[middle].replace(",", "")) * scale
    return format(amount, "f"), values[-1].removesuffix("%")


def _rows(pages: list[str], index: int) -> list[tuple[int, str]]:
    rows = []
    for page in range(index, min(index + 2, len(pages))):
        text = pages[page]
        if page == index:
            text = text[text.index("营业收入") :]
        # A new heading or unit ends the table, including on continuation pages.
        before, *rest = re.split(
            r"基本每股收益|稀释每股收益|单位\s*:|币种\s*:|\(二\)|二、", text, maxsplit=1
        )
        rows.append((page + 1, before))
        if rest:
            break
    return rows


def table_checks(raw_pages: tuple[str, ...], amounts: Row) -> Row | None:
    """Allowlist only known headings. Unsupported or ambiguous cells stay unverified."""
    pages = [
        unicodedata.normalize("NFKC", p).replace("−", "-").replace("\r\n", "\n")
        for p in raw_pages[:4]
    ]
    for index, page in enumerate(pages):
        header, sep, _ = page.partition("营业收入")
        if not sep:
            continue
        compact = "".join(header.split())
        _, heading, layout = compact.rpartition("主要会计数据和财务指标")
        if not heading:
            continue
        known = re.fullmatch(
            r"(?:公司是否需追溯调整或重述以前年度会计数据:否)?单位:(元|千元|万元)(.+)",
            layout,
        )
        if not known or known[2] not in _TABLES:
            if "单位:" in layout or "币种:" in layout:
                # An unknown unit or column layout cannot fall back to the inline-yuan rule.
                return dict(matches={}, scopeNote=None, adjusted=None)
            return None
        width, percent = _TABLES[known[2]]
        rows = _rows(pages, index)
        matches = {}
        adjusted = None
        for key, label in _LABELS.items():
            pattern = re.compile(r"(?m)^[ \t]*" + r"\s*".join(label) + r"\s+([^\n\r]{1,220})$")
            found = [(n, m[1]) for n, text in rows for m in pattern.finditer(text)]
            if len(found) != 1:
                continue
            number, cells = found[0]
            result = _column(cells.split(), width, percent, _SCALE[known[1]])
            if result is None:
                continue
            actual, yoy = result
            if key == "adjusted":
                if yoy != "不适用":
                    adjusted = dict(page=number, amount=actual, yoy=yoy)
            elif amounts.get(key) is not None:
                matches[key] = dict(
                    page=number, amount=actual, match=Decimal(actual) == Decimal(amounts[key])
                )
        note = next(
            (
                i + 1
                for i in range(index, min(index + 2, len(pages)))
                if re.search(r"注:.{0,70}合并报表范围变化", "".join(pages[i].split()))
            ),
            None,
        )
        return dict(matches=matches, scopeNote=note, adjusted=adjusted)
    return None


def _annual_units(context: str, year: int) -> str | None:
    # The intervening balance-sheet block in some summaries shares the currency.
    units = re.findall(
        rf"单位:(元|千元|万元)(?=$|币种:人民币$|项目|{year}年末|"
        rf"[\u3400-\u9fffA-Za-z0-9()]{{2,60}}股份有限公司{year}年年度报告摘要)",
        context,
    )
    if (
        len(units) != context.count("单位:")
        or len(units) > 1
        or (
            "币种:" in context
            and (not context.endswith("币种:人民币") or context.count("币种:") != 1)
        )
    ):
        return None
    return units[0] if units else ""


# Some PDF tables wrap the last decimal digit of *all three* yuan columns.
# Only rejoin that exact layout, retaining the growth cell and every boundary.
_WRAPPED = r"-?[0-9]{1,3}(?:,[0-9]{3}){1,5}\.[0-9]\n[0-9]"
_SPLIT_ROW = re.compile(
    rf"(?m)^{_LABELS['revenue']} ({_WRAPPED})\n({_WRAPPED}) (-?[0-9.]+) ({_WRAPPED})$"
)


def _unwrap_revenue(match: re.Match[str]) -> str:
    return "营业收入 " + " ".join(part.replace("\n", "") for part in match.groups())


def annual_checks(raw_pages: tuple[str, ...], quarter: Row) -> Row:
    """An official annual summary has three year columns, never a quarter/YTD pair."""
    result: Row = dict(matches={}, adjusted=None, scopeNote=None)
    amounts = quarter["points"][0]["amounts"]
    year = int(quarter["period"][:4])
    pages = [
        unicodedata.normalize("NFKC", p).replace("−", "-").replace("\r\n", "\n") for p in raw_pages
    ]
    text = ["".join(p.split()) for p in pages]
    header = re.compile(
        rf"{year}年{year - 1}年本年比上年增减(\(%\))?{year - 2}年"
        r"((?:调整后调整前){0,2})(?=营业收入|总资产)"
    )
    found = [(index, m) for index, t in enumerate(text) for m in header.finditer(t)]
    if len(found) != 1:
        return result
    page, match = found[0]
    preceding = "".join(text[max(0, page - 1) : page]) + text[page][: match.start()]
    _, key, context = preceding[-500:].rpartition("主要会计数据和财务指标")
    if not key:
        return result
    unit = _annual_units(context, year)
    if unit is None:
        return result
    # From this exact header up to the EPS or quarterly breakdown, at most two pages.
    rows = []
    for idx in range(page, min(page + 2, len(pages))):
        raw = pages[idx]
        if idx == page:
            start = re.search(r"\s*".join(re.escape(ch) for ch in match[0]), raw)
            if start is None:
                return result
            raw = raw[start.end() :]
        content, *end = re.split(
            r"基本每股收益|加权平均净资产收益率|分季度|第一季度|单位\s*:|币种\s*:", raw, maxsplit=1
        )
        if match[1] and not match[2] and unit == "元":
            content = _SPLIT_ROW.sub(_unwrap_revenue, content)
        rows.append((idx + 1, content))
        if end:
            break
    splits = match[2].count("调整后调整前")
    for field, label in _LABELS.items():
        if field == "adjusted" or amounts.get(field) is None:
            continue
        rx = re.compile(r"(?m)^[ \t]*" + r"\s*".join(label) + r"\s*(\(元\))?\s+([^\r\n]{1,220})$")
        candidates = [(n, m) for n, s in rows for m in rx.finditer(s)]
        if len(candidates) != 1:
            continue
        n, values = candidates[0]
        tokens = values[2].split()
        if (
            len(tokens) != 4 + splits
            or (not unit and not values[1])
            or (values[1] and unit and unit != "元")
        ):
            continue
        growth = tokens.pop(2 + min(1, splits))
        if growth != "不适用" and (
            growth.endswith("%") == bool(match[1]) or not _RATE.fullmatch(growth.removesuffix("%"))
        ):
            continue
        if not all(_AMOUNT.fullmatch(cell) for cell in tokens):
            continue
        actual = Decimal(tokens[0].replace(",", "")) * _SCALE[unit or "元"]
        result["matches"][field] = dict(
            page=n, amount=format(actual, "f"), match=actual == Decimal(amounts[field])
        )
    return result
