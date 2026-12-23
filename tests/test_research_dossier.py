# ruff: noqa: RUF001
"""Model-independent documentary checks and repeat-title suppression."""

from __future__ import annotations

import pytest

from ashare_decision_engine.features.research_dossier import bid, dossier

PAGES = (
    "本次中标金额约为1.6亿元（含税）。公告不代表本期收入。招标人星辰科技有限公司。招标编号：ACME2025",
    "尚未签订正式合同。",
)
TITLE = "关于项目中标暨关联交易的公告"
STOCK = dict(annual=[dict(year=2023, revenue=2e9)])
RESULT = dict(state="VETO", veto=["风险标记"], gaps=["待核验"], challenges=[])
ITEMS = [
    dict(
        id=i + 1,
        title=title,
        time="2024-03-04",
        kind="news" if i else "notice",
        media="示例",
        source="sina_news" if i else "cninfo",
    )
    for i, title in enumerate(
        [TITLE, "中标星辰科技项目", "星辰科技中标1.6亿元", "中标项目终止风险提示"]
    )
]
NEWS = dict(fingerprint="a" * 64, items=ITEMS)
CONTEXT = dict(news=NEWS, zones={"below": True}, prices={"provisional": ["2024-03-04"]})
PROOFS = {1: dict(award=bid(PAGES, TITLE))}
MODEL = dict(
    fingerprint=NEWS["fingerprint"],
    groups=[
        dict(
            references=[1, 2, 3],
            label="正向",
            topic="订单",
            novelty="进展",
            follow=["毛利率"],
            caution="贡献不确定",
        ),
        dict(
            references=[4],
            label="负向",
            topic="其他",
            novelty="待核实",
            follow=["后续公告"],
            caution="待核实",
        ),
    ],
)


def review(model=None, items=ITEMS):
    return dossier(
        RESULT,
        STOCK,
        {**CONTEXT, "news": {**NEWS, "items": items}},
        model,
        PROOFS,
        dict(state="HELD", freeCash=-20, recurringPct=30),
        "2024-03-05",
    )


def test_award_identity_amount_tax_and_status_with_exact_page_numbers():
    result = bid(PAGES, TITLE)
    assert result["amountCny"] == 1.6e8 and result["amountPage"] == 1
    assert result["tax"] == "含税" and result["customer"] == "星辰科技"
    assert result["unsigned"] == [2] and result["uncertain"] == [1] and result["related"]
    assert bid(("中标金额为1,200万元（不含税）",), TITLE)["amountCny"] == 12e6
    assert bid((*PAGES, "第二项中标金额为80万元"), TITLE)["ambiguous"]
    assert bid(("合同金额100万元",), TITLE) is None
    assert bid(PAGES, "预中标公告") is None
    assert bid(PAGES, "中标更正公告") is None


@pytest.mark.parametrize("model", [None, MODEL])
def test_document_and_repeats_do_not_imply_income_profit_payment_or_a_risk_promotion(model):
    r = review(model)
    assert r["state"] == "VETO" and r["newsWeight"] == 0 and not r["actionable"]
    assert r["eventCount"] == 2 and r["titleCount"] == 4
    event = r["events"][0]
    assert event["references"] == [1, 2, 3] and event["counterLeads"] == [4]
    assert event["realizedRevenue"] is event["profit"] is event["cashFlow"] is None
    assert event["scale"] == dict(year=2023, ratio=8)
    assert len(r["checks"]) == 5 and r["riskVeto"] == ["风险标记"]


def test_ambiguous_article_date_amount_and_label_do_not_supply_verification():
    rows = [dict(x) for x in ITEMS]
    rows[1]["time"] = "2024-02-13"
    rows[2]["title"] = "星辰科技中标9.8亿元"
    assert review(None, rows)["eventCount"] == 4
    rows[1]["time"] = "2025-03-03"
    with pytest.raises(ValueError, match="future title"):
        review(None, rows)
    with pytest.raises(ValueError, match="ambiguous headline"):
        review({**MODEL, "groups": MODEL["groups"] * 2})
    with pytest.raises(ValueError, match="unbound dossier"):
        review({**MODEL, "fingerprint": "b" * 64})
    with pytest.raises(ValueError, match="veto"):
        dossier({**RESULT, "state": "PAPER"}, STOCK, CONTEXT, MODEL, PROOFS, None, "2024-03-04")
