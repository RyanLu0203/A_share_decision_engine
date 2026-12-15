"""Unselected CNINFO notices are checked locally at the original cutoff, never sent to AI."""
# ruff: noqa: RUF001

from __future__ import annotations

from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.data.providers import issuer_documents as adapter
from ashare_decision_engine.features import agent_diagnosis, event_research
from ashare_decision_engine.features.related_party_sales import related_sales
from ashare_decision_engine.interfaces import diagnosis_service
from ashare_decision_engine.orchestration import diagnosis_agent
from ashare_decision_engine.orchestration import diagnosis_documents as docs
from ashare_decision_engine.reporting import diagnosis_opinions, diagnosis_research
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from ashare_decision_engine.storage import event_text
from test_diagnosis_agent import BUNDLE, mock_api
from test_diagnosis_documents import (
    ANNOUNCED,
    INDEX,
    NOTICE,
    NOTICE_PAGES,
    REPORT_PAGES,
    package,
    sources,
)
from test_diagnosis_research import DAY, END, SYM
from test_public_research import layout as layout

DATE = "2025-01-16"
TITLE = "关于2025年度日常关联交易预计的公告"
HEADER = "2025 年预计关联交易类别和金额\n单位：万元"
TABLE = """关联交易类别 关联人 关联交易
内容 定价原则 2025 年度预计金额（不含税）
2024 年 1-10 月已发生金额（不含税）
向关联方销售产品/商品、提供服务
甲 方 及 其 控 制 的 企 业
销售产品/商品、提供服务
参考市场价 2,001.00 987.55
乙方及受同一控制人控制的企业 参考市场价 1,500.12 0.25
小计 3,501.12 987.80
向关联方采购产品/商品、接受服务
甲方及其控制的企业 参考市场价 2,222.00 1,000.00
注 1：2024 年 1-10 月份已发生金额均为未经审计数。
"""
PAGES = ("证券代码：000099 " + TITLE + "\n" + HEADER, TABLE)


def row(number=1, title=TITLE, day=DATE):
    identifier = str(number + 6000000)
    return dict(id=identifier, day=day, title=title, url=f"{INDEX}{day}/{identifier}.PDF")


def pinned(*extra):
    return dict(
        sha="a" * 64,
        symbol=SYM,
        trade_date=END,
        decision_time="2025-01-21T17:00:00+08:00",
        disclosures=[row(), *extra],
    )


def test_scale_scope_and_subtotals_are_explicit_and_purchase_rows_are_excluded():
    result = related_sales(PAGES, TITLE, DATE)
    assert result == {
        "actualYear": 2024,
        "actualMonths": 10,
        "actualUnaudited": True,
        "estimateYear": 2025,
        "taxExcluded": True,
        "page": 2,
        "parties": [
            dict(party="甲方及其控制的企业", actualWan="987.55", estimateWan="2001.00"),
            dict(party="乙方及受同一控制人控制的企业", actualWan="0.25", estimateWan="1500.12"),
        ],
    }
    assert related_sales(PAGES, TITLE, "2024-10-31") is None
    assert related_sales(PAGES, TITLE.replace("2025", "2026"), DATE) is None
    assert related_sales(PAGES * 2, TITLE, DATE) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("万元", "元"),
        ("不含税", "含税"),
        ("销售产品", "采购产品"),
        ("2,001.00", "2,01.00"),
        ("小计", "合计"),
        ("987.80", "987.78"),
        ("987.55", "未知"),
        ("2024 年", "2025 年"),
        ("未经审计数", "不完整"),
        ("参考市场价", "协议价"),
        ("2,001.00 987.55", "2,001.00987.55"),
    ],
)
def test_uncertain_units_or_scope_produce_no_attribution(before, after):
    assert related_sales(tuple(p.replace(before, after) for p in PAGES), TITLE, DATE) is None


def test_selected_notices_remain_first_then_dated_risks_within_three_slots():
    data, q, news = package()
    before = deepcopy(news)
    limit = pinned(
        row(2, "关于立案的公告"), row(3, "关于业绩快报的公告"), row(4, "风险提示公告", END)
    )
    plan = docs._plan(SYM, news, q, limit)
    assert list(plan) == ["report", "2", "index-6000002", "index-6000003"]
    assert news == before
    assert set(docs._plan(SYM, news, q)) == {"report", "2"}
    assert list(docs._plan(SYM, news, q, pinned(row(2, day=END)))) == [
        "report",
        "2",
        "index-6000001",
    ]
    for detail in (
        pinned() | {"symbol": "000001.SZ"},
        pinned() | {"trade_date": NOTICE},
        pinned(row(2, day="2025-01-14")),
        pinned(row()),
        pinned(row(3) | {"url": "https://example.invalid"}),
    ):
        with pytest.raises(ValueError):
            docs._plan(SYM, news, q, detail)
    assert not data["sample"]


def setup_index(monkeypatch):
    data, q, news = package()
    detail = pinned()
    data["center"]["details"][SYM] = detail
    sources(monkeypatch)
    monkeypatch.setattr(
        event_text,
        "pdf_pages",
        lambda body: {ANNOUNCED: REPORT_PAGES, NOTICE: NOTICE_PAGES, DATE: PAGES}[
            body[5:].decode()
        ],
    )
    return data, q, news, detail


def test_local_supplement_replays_original_detail_and_cannot_change_scores(layout, monkeypatch):
    data, q, news, detail = setup_index(monkeypatch)
    c = data["center"]
    layout.reports.mkdir(exist_ok=True, parents=True)
    calls = mock_api(monkeypatch)
    before = deepcopy(c["reports"][SYM])
    body = diagnosis_agent.request_body(news, event_research.background(data, SYM))
    digest = docs.collect(layout.reports, news, q, detail=detail)
    record = docs.load(layout.reports, digest, news, q, detail=detail)
    docs.attach(layout.reports, data, [digest])
    assert c["documents"][SYM] == record
    assert record["indexDetail"] == detail["sha"]
    assert record["sources"][1]["checks"]["relatedSales"]["parties"][0]["actualWan"] == "987.55"
    assert not calls and TITLE.encode() not in body
    assert diagnosis_agent.request_body(news, event_research.background(data, SYM)) == body
    args = (data["stocks"][0], c["rows"][SYM], c["market"], c["reports"][SYM], q, None)
    same = agent_diagnosis.opinion(*args)
    p = agent_diagnosis.opinion(*args, documents=record)
    assert p["state"] == same["state"] and p["newsWeight"] == 0 and before == c["reports"][SYM]
    assert "关联交易" in p["answers"][-1] and any("未经审计" in x for x in p["challenges"])
    for wrong in (
        None,
        detail | {"sha": "b" * 64},
        detail | {"disclosures": []},
        detail | {"decision_time": "2100-01-01T00:00:00+08:00"},
    ):
        with pytest.raises(ValueError):
            docs.load(layout.reports, digest, news, q, detail=wrong)
    bad = read_report(layout.reports, docs.GROUP, digest)
    bad["sources"][1]["checks"]["relatedSales"]["parties"][0]["estimateWan"] = "1"
    other = save_receipt(layout.reports, docs.GROUP, bad)
    with pytest.raises(ValueError):
        docs.load(layout.reports, other.stem, news, q, detail=detail)


def test_local_supplement_service_saves_bound_receipt_without_paid_request(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    data, _, news, detail = setup_index(monkeypatch)
    calls = mock_api(monkeypatch)
    ctx = data["center"]["research"][SYM]
    monkeypatch.setattr(diagnosis_service, "last_cutoff", lambda now: DAY)
    monkeypatch.setattr(diagnosis_service, "render", lambda data, session: session.encode())
    for module in (diagnosis_service, diagnosis_research):
        monkeypatch.setattr(module, "research", lambda *args: deepcopy(ctx))
    base = "http://127.0.0.1:8753"
    app = diagnosis_service.create_center(layout, BUNDLE, data, port=8753, network=True)
    with TestClient(app, base_url=base) as client:
        headers = {
            "X-Research-Session": client.get("/").text,
            "Origin": base,
            "X-Context": ctx["sha"],
            "X-Titles": news["fingerprint"],
            "X-Detail": detail["sha"],
        }
        url = "/local/agent/" + SYM
        reply = client.post(url, headers={**headers, "X-Mode": "documents"})
        assert reply.status_code == 200
        result = reply.json()
        assert result["documents"]["indexDetail"] == detail["sha"]
        monkeypatch.setattr(adapter, "download", lambda *_: pytest.fail("unexpected download"))
        assert (
            client.post(url, headers={**headers, "X-Mode": "documents"}).json()["documents"]
            == result["documents"]
        )
        assert not calls
        history = result["history"]
        assert diagnosis_opinions.replay(layout, history["sha"], base=data) == history
