"""Event dossiers. Claims need public citations. Text never changes a risk gate or score."""
# ruff: noqa: RUF001

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from ashare_decision_engine.features.entry_conditions import PERMISSIONS

type Row = dict[str, Any]
VERSION = "public-evidence-review.v2"
_BID = re.compile(
    r"中标金额(?:合计)?(?:约)?(?:为|是|[:：])?(?:人民币)?([0-9][0-9,，]*(?:\.[0-9]+)?)(亿元|万元|元)(?:人民币)?[（(]?(不含税|含税)?"
)
_SCALE = {"亿元": 10**8, "万元": 10000, "元": 1}
_COUNTERPARTY = re.compile(
    r"(?:招标人|采购人|招标单位)[：:]?([\u4e00-\u9fff]{2,20}?)(?:通信)?(?:股份)?有限公司"
)
_NON_BINDING = re.compile(
    "尚未签(?:署|订)(?:正式|相关|书面|具体)?合同|合同尚未签(?:订|署)|尚需签(?:订|署)正式合同"
)
_UNCERTAIN = re.compile("不代表.{0,45}收入|不等于.{0,35}收入|对.{0,36}影响.{0,12}不确定")
_CAUTION = re.compile(
    "澄清|终止|风险提示|未达|未获|取消|撤销|延期|否认|不属实|问询|质疑|诉讼|立案|中止|更正"
)


def bid(pages: tuple[str, ...], title: str) -> Row | None:
    """Parse only explicit award fields on one page. Never join a counterparty's table totals."""
    if "中标" not in title or any(t in title for t in ("候选", "预中标", "更正", "取消", "终止")):
        return None
    compact = ["".join(page.split()) for page in pages]
    bids = []
    for page, line in enumerate(compact, 1):
        for match in _BID.finditer(line):
            amount, scale, tax = match.groups()
            if not re.fullmatch(
                r"(?:[0-9]{1,14}|[0-9]{1,3}(?:[,，][0-9]{3}){1,4})(?:\.[0-9]{1,6})?", amount
            ):
                continue
            cny = Decimal(amount.replace(",", "").replace("，", "")) * _SCALE[scale]
            if 0 < cny < 10**16:
                bids.append((cny, tax, page, "约" in match[0]))
    if not bids:
        return None
    if len({(value, tax) for value, tax, _, _ in bids}) != 1:
        return dict(ambiguous=True, pages=sorted({p for _, _, p, _ in bids}))
    amount_cny, tax, page, approx = bids[0]
    combined = "".join(compact)
    counterparties = {x for x in _COUNTERPARTY.findall(combined) if len(x) >= 3}
    project = sorted(set(re.findall(r"招标编号[:：]([a-zA-Z0-9][a-zA-Z0-9.-]{4,50})", combined)))
    return dict(
        ambiguous=False,
        amountCny=float(amount_cny),
        tax=tax,
        amountPage=page,
        approximate=approx,
        customer=next(iter(counterparties)) if len(counterparties) == 1 else None,
        project=project[0] if len(project) == 1 else None,
        related="关联交易" in title,
        unsigned=[j for j, x in enumerate(compact, 1) if _NON_BINDING.search(x)],
        uncertain=[j for j, x in enumerate(compact, 1) if _UNCERTAIN.search(x)],
    )


def _linked(title: Row, notice: Row, award: Row) -> bool:
    if title["kind"] == "notice" or award["ambiguous"] or "中标" not in title["title"]:
        return False
    diff = abs(
        (date.fromisoformat(title["time"][:10]) - date.fromisoformat(notice["time"][:10])).days
    )
    if diff > 2 or _CAUTION.search(title["title"]):
        return False
    identity = any(
        key and key in title["title"] for key in (award.get("project"), award.get("customer"))
    )
    amounts = re.findall(r"([0-9]+(?:\.[0-9]+)?)亿元", title["title"])
    if amounts and not all(abs(float(v) * 10**8 / award["amountCny"] - 1) <= 0.01 for v in amounts):
        return False
    return identity


def _partition(items: dict[int, Row], groups: list[Row], proofs: dict[int, Row]) -> list[list[int]]:
    """A unique issuer link outranks a title cluster. Never merge two different notices."""
    candidates: dict[int, list[int]] = {}
    labels: dict[int, int] = {}
    for n, group in enumerate(groups):
        for key in group["references"]:
            if key not in items or key in labels:
                raise ValueError("ambiguous headline identity")
            labels[key] = n
    if groups and set(labels) != set(items):
        raise ValueError("missing model coverage")
    for k, proof in proofs.items():
        if k not in items or items[k]["kind"] != "notice" or items[k]["source"] != "cninfo":
            raise ValueError("wrong notice")
        if award := proof.get("award"):
            for other, item in items.items():
                if _linked(item, items[k], award):
                    candidates.setdefault(other, []).append(k)
    clusters: dict[tuple[str, int], list[int]] = {}
    for key, item in items.items():
        anchor = candidates.get(key, [])
        if len(anchor) == 1:
            scope = ("notice", anchor[0])
        elif item["kind"] == "notice":
            scope = ("notice", key)
        elif key in labels and not _CAUTION.search(item["title"]):
            scope = ("model", labels[key])
        else:
            scope = ("title", key)
        clusters.setdefault(scope, []).append(key)
    return sorted(clusters.values(), key=min)


def _event(
    refs: list[int],
    items: dict[int, Row],
    groups: list[Row],
    proofs: dict[int, Row],
    day: str,
    baseline: Row,
) -> Row:
    related = [g for g in groups if set(g["references"]) & set(refs)]
    mentions = [items[r] for r in refs]
    titles = " ".join(m["title"] for m in mentions)
    latest = max(m["time"][:10] for m in mentions)
    age = (date.fromisoformat(day) - date.fromisoformat(latest)).days
    if age < 0:
        raise ValueError("future title")
    docs = [proofs[k] for k in refs if k in proofs]
    labels = {g["label"] for g in related}
    direction = next(iter(labels)) if len(labels) == 1 else "不确定"
    evidence = (
        "原文身份已核对"
        if docs
        else "仅公告索引"
        if any(m["kind"] == "notice" for m in mentions)
        else "媒体标题"
    )
    follow = [t for g in related for t in g["follow"]]
    limits = [g["caution"] for g in related]
    if any(kw in titles for kw in ("持续供货", "已持续", "供应商", "已向")):
        limits.append("持续供货不能确认新增订单，仍需核对增量和毛利")
        follow.extend(["新增合同", "分部收入", "分部毛利率"])
    if re.search("框架|意向|战略合作", titles):
        limits.append("合作意向尚缺实际订单和交付证据")
        follow.extend(["正式合同", "交付节点"])
    if "担保" in titles:
        limits.append("担保额度不能确认为实际损失")
        follow.extend(["担保余额", "逾期与代偿"])
    if re.search(r"传闻|据传|网传|是否|[?？]", titles) or len(labels) > 1:
        direction = "不确定"
        limits.append("来源或方向仍有疑问")
    award = docs[0].get("award") if docs else None
    scale = None
    counter = [k for k, a in items.items() if k not in refs and _CAUTION.search(a["title"])]
    if award:
        if award["ambiguous"]:
            limits.append("发现多个公告金额，暂停提取")
        else:
            if award["unsigned"]:
                limits.append("公告日尚未签订正式合同")
            if award["uncertain"]:
                limits.append("公司提示收入或业绩贡献存在不确定性")
            if award["related"]:
                limits.append("关联交易，需核查定价和审议程序")
            if baseline.get("revenue", 0) and baseline["revenue"] > 0:
                scale = dict(
                    year=baseline["year"], ratio=100 * award["amountCny"] / baseline["revenue"]
                )
            limits.append("仅比较项目规模，税额、交付、验收、毛利和回款均会改变实际影响")
            follow.extend(["签约公告", "履约与验收", "分部毛利率", "经营现金流"])
    if not limits:
        limits.append("当前材料未证实业绩贡献")
    novelty = list(dict.fromkeys(g["novelty"] for g in related))
    return dict(
        references=refs,
        source=evidence,
        asOf=latest,
        ageDays=age,
        freshness="超出两周" if age > 14 else "两周内",
        label=direction,
        topic="项目中标" if award else (related[0]["topic"] if related else "待分类"),
        novelty=novelty[0] if len(novelty) == 1 else "待核实",
        evidence=docs,
        scale=scale,
        limitations=list(dict.fromkeys(limits)),
        follow=list(dict.fromkeys(follow or ["后续公告"])),
        counterLeads=counter,
        expectation="无事前预期基准",
        realizedRevenue=None,
        profit=None,
        cashFlow=None,
        weight=0,
    )


def dossier(
    result: Row,
    stock: Row,
    context: Row | None,
    model: Row | None,
    proofs: dict[int, Row],
    enterprise: Row | None,
    as_of: str,
) -> Row:
    news = (context or {}).get("news", {})
    articles = news.get("items", [])
    items = {a["id"]: a for a in articles}
    if (
        len(items) != len(articles)
        or len(articles) > 8
        or (model and model["fingerprint"] != news.get("fingerprint"))
    ):
        raise ValueError("unbound dossier")
    groups = (model or {}).get("groups", [])
    date_key = as_of[:10]
    baseline: Row = max(
        (y for y in stock["annual"] if y["year"] < int(as_of[:4])),
        key=lambda x: x["year"],
        default={},
    )
    units = [
        _event(g, items, groups, proofs, date_key, baseline)
        for g in _partition(items, groups, proofs)
    ]
    checks = list(result["challenges"])
    value = enterprise or {}
    if value.get("state") == "HELD":
        checks.append("企业价值口径待核实，暂不使用倍数比较")
    if value.get("freeCash") is not None and value["freeCash"] < 0:
        checks.append("年报经营现金流低于购建长期资产支出")
    if value.get("recurringPct") is not None and value["recurringPct"] < 80:
        checks.append("扣非归母利润低于归母利润的 80%，需核查非经常性收益")
    zones = (context or {}).get("zones") or {}
    if zones.get("below"):
        checks.append("已跌破前一个交易日可见的支撑区")
    if (context or {}).get("prices", {}).get("provisional"):
        checks.append("最新成交额为暂估，等待精确数据核实")
    if not items:
        checks.append("本次没有可分析的公开标题")
    if result["veto"] and result["state"] != "VETO":
        raise ValueError("risk veto was not applied")
    return dict(
        version=VERSION,
        source="DeepSeek + 本地核对" if model else "本地证据核对",
        state=result["state"],
        titleCount=len(items),
        eventCount=len(units),
        events=units,
        sourceMap={
            str(i): dict(title=a["title"], date=a["time"], media=a["media"])
            for i, a in items.items()
        },
        checks=list(dict.fromkeys(checks)),
        riskVeto=result["veto"],
        evidenceGaps=result["gaps"],
        financialBasis={k: value.get(k) for k in ("state", "multiple", "peerMedian", "cashYield")},
        technicalBasis={
            k: zones.get(k) for k in ("available", "frozenAt", "breakout", "below", "adx")
        },
        newsWeight=0,
        **PERMISSIONS,
    )
