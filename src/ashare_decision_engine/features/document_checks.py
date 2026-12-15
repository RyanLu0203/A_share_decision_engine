"""Narrow local checks against issuer text, separate from news interpretation."""
# ruff: noqa: RUF001

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Any

from ashare_decision_engine.features.quarterly_document import annual_checks, table_checks

type Row = dict[str, Any]


def _clean(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).replace("−", "-")


def _references(pages: list[str], start: int, end: int) -> list[int]:
    return [
        k
        for k in range(1, len(pages) + 1)
        if len("".join(pages[:k])) > start and len("".join(pages[: k - 1])) < end
    ]


def _exposure(pages: list[str], news: Row) -> list[Row]:
    """A specific principal cap, never aggregate guarantee limits or actual defaults."""
    text = "".join(pages)
    results = []
    for m in re.finditer(
        r"约定为子公司([^()，,。]{3,48})\(以下简称[“\"]([^”\"]{3,12})[”\"]\)"
        r"[^。]{0,160}?连带责任保证[^。]{0,110}?授信本金余额之和\(最高限额为人民币"
        r"([0-9]{1,3}(?:,[0-9]{3})*|[0-9]{1,14})(\.[0-9]{1,2})?(万|亿)?元\)",
        text,
    ):
        company, alias, whole, part, unit = m.groups()
        if alias not in company or alias in {"本公司", "子公司", "控股子公司", "全资子公司"}:
            continue
        number = Decimal(whole.replace(",", "") + (part or ""))
        if number <= 0:
            continue
        amount = format(number * {None: 1, "万": 10_000, "亿": 100_000_000}[unit], "f")
        titles = [
            x["id"] for x in news["items"] if x["kind"] == "news" and alias in _clean(x["title"])
        ]
        results.append(
            dict(
                alias=alias,
                company=company,
                principalLimitCny=amount,
                relatedTitles=titles,
                pages=_references(pages, m.start(), m.end()),
            )
        )
    return results


_YTD = re.compile(
    r"(?:%|——|----)(?:\(注\))?(-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,18})\.[0-9]{2})"
    r"(-?[0-9]{1,6}\.[0-9]{2})%(?:\(注\))?$"
)


def _statement(pages: list[str], quarter: Row) -> Row:
    point = quarter["points"][0]
    matches = {}
    note = None
    adjusted = None
    for page, text in enumerate(pages[:4], 1):
        if "主要会计数据" not in text or "年初至报告期末" not in text:
            continue
        # Require a literal amount on the named row. Do not import a missing amount.
        for key, start, stop in (
            ("revenue", "营业收入\\(元\\)", "归属于"),
            ("profit", "归属于上市公司股东的净利润\\(元\\)", "归属于"),
            ("cfo", "经营活动产生的现金流量净额\\(元\\)", "基本每股收益"),
        ):
            row = re.search(start + r"(.{1,126}?)" + stop, text)
            amount = point["amounts"].get(key)
            if row and amount is not None:
                # The last amount on a YTD row, before its final growth column.
                pair = _YTD.search(row[1])
                if pair:
                    actual = Decimal(pair[1].replace(",", ""))
                    matches[key] = dict(
                        page=page, match=actual == Decimal(amount), amount=format(actual, "f")
                    )
        adjusted_row = re.search(r"扣除非经常性损益的净利润\(元\)(.{1,126}?)经营活动", text)
        if adjusted_row:
            pair = _YTD.search(adjusted_row[1])
            if pair:
                adjusted = dict(page=page, amount=pair[1].replace(",", ""), yoy=pair[2])
        if re.search(r"注:.{0,70}合并报表范围变化", text):
            note = page
        break
    return dict(matches=matches, scopeNote=note, adjusted=adjusted)


def _title_matches(
    first: str, cover: str, titles: tuple[str, ...], short_name: str, prefix: str, notice: bool
) -> bool:
    """Only strip an index abbreviation independently identified on the cover."""
    if not prefix and any(_clean(t) in cover for t in titles):
        return True
    if prefix.endswith("股份有限公司"):
        return any(_clean(line) == prefix for line in first[:1800].splitlines()) and any(
            prefix + _clean(t) in cover for t in titles
        )
    name = _clean(short_name)
    header = unicodedata.normalize("NFKC", first[:1800])
    if len(name) < 2 or not re.search(
        r"(?:证券|股票)简称\s*:\s*" + re.escape(name) + r"(?=\s|$)", header
    ):
        return False
    if not notice:
        return prefix == name and any(_clean(t) in cover for t in titles)
    for title in titles:
        text = _clean(title)
        tail = text.removeprefix(name).removeprefix(":")
        heading = any(_clean(line) == tail for line in first[:1800].splitlines())
        if (
            text.startswith(name)
            and tail in cover
            and (len(tail) >= 8 or (len(tail) >= 6 and heading))
        ):
            return True
    return False


def inspect(
    pages: tuple[str, ...],
    *,
    symbol: str,
    titles: tuple[str, ...],
    news: Row,
    quarter: Row | None,
    issuer_prefix: str = "",
    legacy: bool = False,
    annual: bool = False,
) -> Row:
    if not pages or len(pages) > 100 or sum(map(len, pages)) > 250_000:
        raise ValueError("unsupported page count or document length")
    content = [_clean(x) for x in pages]
    cover = content[0][:1400]
    first = pages[0]
    if annual:
        if legacy or not quarter or not quarter["period"].endswith("-12-31"):
            raise ValueError("annual filing period mismatch")
        cover = cover.replace("公司代码:", "证券代码:")
        first = first.replace("公司简称", "证券简称")
    codes = set(re.findall(r"(?:证券|股票)代码:([0-9]{6})(?!\d)", cover))
    linked = (
        any(_clean(t) in cover for t in titles)
        if legacy
        else _title_matches(
            first, cover, titles, news.get("name", ""), issuer_prefix, quarter is None
        )
    )
    if codes != {symbol[:6]} or not linked:
        raise ValueError("issuer or title does not match the original index")
    if quarter is not None:
        if annual:
            return annual_checks(pages, quarter)
        if not legacy:
            checks = table_checks(pages, quarter["points"][0]["amounts"])
            if checks is not None:
                return checks
        return _statement(content, quarter)
    return dict(
        exposures=_exposure(content, news) if any("担保" in t for t in titles) else [],
        noOverduePages=[
            k
            for k, v in enumerate(content, 1)
            if re.search(r"公司(?:及(?:其)?(?:控股)?子公司)?无逾期对外担保[。、,，]", v)
        ],
    )
