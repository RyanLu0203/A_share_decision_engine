"""Match the current annual column in a single, dated issuer summary."""

# ruff: noqa: RUF001
from __future__ import annotations

from datetime import date

import pytest

from ashare_decision_engine.data.providers import issuer_documents as source
from ashare_decision_engine.features.document_checks import inspect
from ashare_decision_engine.orchestration import diagnosis_documents as docs
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from ashare_decision_engine.storage import event_text
from test_diagnosis_documents import INDEX, SYM, package

DAY = "2024-04-15"
PERIOD = "2023-12-31"
TITLE = "2023年年度报告摘要"
COVER = "公司代码：000099 公司简称：示例公司\n" + TITLE
SECTION = "公司主要会计数据和财务指标\n"
HEADER = "2023年 2022年 本年比上年增减(%) 2021年\n"
REVENUE = "营业收入 1,123.40 1,000.00 12.34 900.00\n"
SH = SECTION + "单位：元 币种：人民币\n" + HEADER + REVENUE
MORE = """归属于上市公司股东的净
利润 15.10 15.10 0.00 13.00
经营活动产生的现金流量
净额 -56.00 30.00 不适用 40.00
基本每股收益 0.1 0.2 -50.0 0.1"""
ITEM = dict(day=DAY, title="示例公司：2023年度报告_摘要", url=INDEX + DAY + "/100000005.PDF")


def annual():
    _, q, news = package()
    news["name"] = "示例公司"
    news["items"] = [r for r in news["items"] if r["kind"] != "notice"]
    q["period"] = PERIOD
    q["points"][0].update(period=PERIOD, disclosed=dict(income=[DAY, DAY]))
    return q, news


def check(*pages, cover=COVER, prefix="示例公司"):
    q, news = annual()
    return inspect(
        (cover, *pages),
        symbol=SYM,
        titles=source.summary_titles(PERIOD),
        quarter=q,
        news=news,
        issuer_prefix=prefix,
        annual=True,
    )["matches"]


def test_current_annual_column_with_page_boundaries_and_restatements():
    data = check(SH, MORE)
    assert all(item["match"] for item in data.values())
    assert data["cfo"] == dict(amount="-56.00", page=3, match=True)
    assert data["revenue"] == dict(amount="1123.40", page=2, match=True)
    restated = SH.replace("营业收入", "调整后 调整前 调整后 调整前\n营业收入").replace(
        "1,123.40 1,000.00 12.34 900.00", "1,000.00 1,123.40 1,100.00 -10.98 900.00 990.00"
    )
    assert check(restated)["revenue"] == dict(page=2, amount="1000.00", match=False)
    assert check(SH, "单位：万元\n" + MORE).keys() == {"revenue"}
    assert check(SH.replace("单位：元", "单位：千元"))["revenue"]["amount"] == "1123400.00"
    assert check(SH.replace("单位：元", "单位：万元"))["revenue"]["amount"] == "11234000.00"


def test_explicit_inline_yuan_and_wrapped_money_cells():
    inline = (
        SECTION
        + HEADER.replace("(%)", "")
        + REVENUE.replace("收入", "收入（元）").replace("12.34 ", "12.34% ")
    )
    assert check(inline)["revenue"]["match"]
    assert not check(inline.replace("（元）", ""))
    wrapped = SH.replace(REVENUE, "营业收入 1,123.4\n0\n1,000.0\n0 12.34 1,100.0\n0\n")
    assert check(wrapped)["revenue"]["match"]
    assert not check(wrapped.replace("1,100.0\n0", "1,100.00"))
    assert not check(wrapped.replace("1,123.4\n0", "1,123.4\n0\n1"))


@pytest.mark.parametrize(
    "bad",
    [
        SH.replace("人民币", "美元"),
        SH.replace("元", "元人民币以外"),
        SH.replace("币种：人民币", "单位：万元"),
        SH.replace("营业收入", "营业总收入"),
        SH.replace("单位：元", "单位：千元").replace("收入", "收入（元）"),
        SH.replace("2022年", "2020年"),
        SH.replace("2023年", "2024年"),
        SH.replace("1,123.40", "11,23.40"),
        SH.replace("1,123.40 ", ""),
        SH.replace("12.34 ", "12.34% "),
        SH.replace("1,123.40", "不适用"),
        SH.replace(SECTION, ""),
        SH + SH,
        SH + REVENUE,
    ],
)
def test_ambiguous_tables_and_wrong_currency_are_not_confirmed(bad):
    assert not check(bad)


def test_summary_cover_and_period_are_verified():
    for cover in (
        COVER.replace("000099", "000098"),
        COVER.replace("示例公司", "其他公司"),
        COVER.replace("摘要", ""),
        COVER.replace("2023", "2022"),
    ):
        with pytest.raises(ValueError, match="issuer or title"):
            check(SH, cover=cover)
    with pytest.raises(ValueError, match="December"):
        source.summary_titles("2023-09-30")
    with pytest.raises(ValueError, match="filing day"):
        source.locate(SYM, PERIOD, "2023-12-31")
    assert source.report_prefix(TITLE, PERIOD) is None
    for title in (TITLE + "更正", "关于" + TITLE, TITLE.replace("摘要", ""), "2022年年度报告摘要"):
        assert source.report_prefix(title, PERIOD, summary=True) is None


def test_summary_receipt_and_replay_never_select_full_or_repeated_document(monkeypatch, tmp_path):
    q, news = annual()
    rows = [ITEM, ITEM | dict(title="2023年年度报告"), ITEM | dict(title="关于" + TITLE)]

    def fetch(symbol, day):
        assert symbol == SYM and day == date.fromisoformat(DAY)
        return {}

    monkeypatch.setattr(source, "fetch_annual_index", fetch)
    monkeypatch.setattr(source, "validate_disclosures", lambda doc, day: rows)
    monkeypatch.setattr(source, "download", lambda url, day: b"%PDF-synthetic")
    monkeypatch.setattr(event_text, "pdf_pages", lambda body: (COVER, SH, MORE))
    sha = docs.collect(tmp_path, news, q)
    (item,) = docs.load(tmp_path, sha, news, q)["sources"]
    assert item["reportKind"] == docs.SUMMARY
    assert item["category"] == "category_ndbg_szsh"
    assert item["error"] is None and item["checks"]["matches"] == check(SH, MORE)
    record = read_report(tmp_path, docs.GROUP, sha)
    record["sources"][0]["category"] = ""
    bad = save_receipt(tmp_path, docs.GROUP, record).stem
    with pytest.raises(ValueError, match="annual report index"):
        docs.load(tmp_path, bad, news, q)
    rows.append(ITEM | dict(title=TITLE))
    failed = docs.collect(tmp_path, news, q)
    (failure,) = docs.load(tmp_path, failed, news, q)["sources"]
    assert failure["error"] == "INDEX" and "checks" not in failure
