"""Verify one explicit net-of-tax related-party sales table. No order attribution."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Any

type Row = dict[str, Any]
_HEADER = re.compile(
    r"([0-9]{4})年预计关联交易类别和金额单位:万元关联交易类别关联人关联交易内容定价原则"
    r"\1年度预计金额\(不含税\)([0-9]{4})年1-([1-9]|1[0-2])月已发生金额\(不含税\)"
    r"向关联方销售产品/商品、提供服务"
)
_AMOUNT = r"([0-9]{1,3}(?:,[0-9]{3}){1,4}\.[0-9]{2}|[0-9]{1,15}\.[0-9]{2})"
_PAIR = re.compile(r"(.*?)\s+" + _AMOUNT + r"\s+" + _AMOUNT)
_PARTY = re.compile(
    r"([\u3400-\u9fffA-Za-z0-9()]{2,38}(?:及其控制的企业|及受同一控制人控制的企业))"
    r"(?:销售产品/商品、提供服务)?参考市场价"
)


def _sales(lines: list[str]) -> list[Row]:
    # Keep cells delimited by actual whitespace, even when labels wrap over several lines.
    rows: list[Row] = []
    label = ""
    for line in lines:
        if len(line) > 220:
            break
        pair = _PAIR.fullmatch(line.strip())
        if not pair:
            label += "".join(line.split())
            if len(label) > 90:
                break
            continue
        label += "".join(pair[1].split())
        estimate, actual = (Decimal(v.replace(",", "")) for v in pair.groups()[1:])
        if label == "小计":
            if (
                rows
                and sum(Decimal(r["estimateWan"]) for r in rows) == estimate
                and sum(Decimal(r["actualWan"]) for r in rows) == actual
            ):
                return rows
            break
        name = _PARTY.fullmatch(label)
        if not name or len(rows) >= 8 or any(r["party"] == name[1] for r in rows):
            break
        rows.append(
            dict(party=name[1], estimateWan=format(estimate, "f"), actualWan=format(actual, "f"))
        )
        label = ""
    return []


def related_sales(pages: tuple[str, ...], title: str, day: str) -> Row | None:
    """Only one table, explicit period, currency, audit status and matching subtotals."""
    if "年度日常关联交易预计" not in "".join(title.split()):
        return None
    observed = date.fromisoformat(day)
    eligible = [unicodedata.normalize("NFKC", p) for p in pages[:4]]
    if len(_HEADER.findall("".join("".join(eligible).split()))) != 1:
        return None
    prior = ""
    tables = []
    for page, raw in enumerate(eligible, 1):
        lines = raw.splitlines()
        text = "".join("".join(lines).split())
        heading = prior[-120:]
        prior = text
        for k, line in enumerate(lines):
            heading = (heading + "".join(line.split()))[-240:]
            if not heading.endswith("提供服务"):
                continue
            match = _HEADER.search(heading)
            if not match or match.end() != len(heading):
                continue
            future, year, month = map(int, match.groups())
            if (
                future != year + 1
                or f"{future}年度" not in "".join(title.split())
                or (year, month) >= (observed.year, observed.month)
                or f"{year}年1-{month}月份已发生金额均为未经审计数" not in text
            ):
                return None
            rows = _sales(lines[k + 1 : k + 42])
            if not rows:
                return None
            tables.append(
                dict(
                    page=page,
                    actualYear=year,
                    actualMonths=month,
                    estimateYear=future,
                    taxExcluded=True,
                    actualUnaudited=True,
                    parties=rows,
                )
            )
            break
    return tables[0] if len(tables) == 1 else None
