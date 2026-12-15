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
