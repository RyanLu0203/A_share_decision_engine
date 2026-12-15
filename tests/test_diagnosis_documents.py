"""Public PDF identity, exact rows, partial evidence, conflicting amounts and consent boundary."""
# ruff: noqa: RUF001

from __future__ import annotations

from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.data.providers import issuer_documents as adapter
from ashare_decision_engine.features import agent_diagnosis, document_checks
from ashare_decision_engine.interfaces import diagnosis_service
from ashare_decision_engine.orchestration import diagnosis_documents as documents
from ashare_decision_engine.reporting import diagnosis_opinions as opinions
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from ashare_decision_engine.storage import event_text
from test_diagnosis_agent import BUNDLE, fixture, mock_api
from test_diagnosis_research import DAY, END, SYM
from test_public_research import layout as layout

ANNOUNCED = "2024-10-20"
NOTICE = "2025-01-15"
INDEX = "https://static.cninfo.com.cn/finalpage/"
FILING = "2024年第三季度报告"
TITLE = "关于提供担保的进展公告"
REPORT_PAGES = (
    "证券代码：000099 示例公司 2024 年第三季度报告",
    """主要会计数据 年初至报告期末
营业收入（元）3.001.25%1,123.402.50%归属于上市公司股东的净利润（元）
8.001.25%15.10-8.50%归属于上市公司股东的扣除非经常性损益的净利润（元）2.001.11%19.005.32%经营活动
产生的现金流量净额（元）————-56.00-119.88%基本每股收益 0.1
注：因合并报表范围变化""",
)
NOTICE_PAGES = (
    "证券代码：000099 示例公司 "
    + TITLE
    + " 约定为子公司浙江示例科技有限公司（以下简称“示例科技”）提供连带责任保证",
    "授信本金余额之和（最高限额为人民币2,000万元）。另一项5,000万元。",
    "公司及子公司无逾期对外担保。",
)


def package():
    data = fixture()
    c = data["center"]
    q = c["quarterly"]["rows"][SYM]
    q["points"][0].update(
        disclosed=dict(income=[ANNOUNCED, ANNOUNCED]),
        amounts=dict(revenue="1123.40", profit="15.10", cfo="-56.00"),
    )
    news = c["research"][SYM]["news"]
    news["items"][0]["title"] = "示例科技向汽车公司持续供货"
    news["items"][1].update(
        kind="notice",
        source="cninfo",
        url=INDEX + NOTICE + "/1212345678.PDF",
        title=TITLE,
        time=NOTICE,
    )
    return data, q, news


def sources(monkeypatch):
    def locate(symbol, period, day):
        assert symbol == SYM and day == ANNOUNCED
        return dict(title=FILING, url=INDEX + day + "/100000005.PDF", day=day)

    monkeypatch.setattr(adapter, "locate", locate)
    monkeypatch.setattr(adapter, "download", lambda url, day: b"%PDF-" + day.encode())
    monkeypatch.setattr(
        event_text,
        "pdf_pages",
        lambda body: REPORT_PAGES if body.endswith(ANNOUNCED.encode()) else NOTICE_PAGES,
    )


def test_numeric_footnotes_and_cap_are_bound_to_actual_pages():
    data, quarter, news = package()
    report = document_checks.inspect(
        REPORT_PAGES, symbol=SYM, titles=(FILING,), news=news, quarter=quarter
    )
    assert set(report["matches"]) == {"profit", "revenue", "cfo"}
    assert all(v["match"] and v["page"] == 2 for v in report["matches"].values())
    assert report["scopeNote"] == 2 and report["adjusted"]["yoy"] == "5.32"
    notice = document_checks.inspect(
        NOTICE_PAGES, symbol=SYM, titles=(TITLE,), news=news, quarter=None
    )
    assert notice["exposures"] == [
        dict(
            company="浙江示例科技有限公司",
            alias="示例科技",
            principalLimitCny="20000000",
            pages=[1, 2],
            relatedTitles=[1],
        )
    ]
    assert notice["noOverduePages"] == [3]
    q_copy = deepcopy(quarter)
    q_copy["points"][0]["amounts"]["profit"] = "15.12"
    other = document_checks.inspect(
        REPORT_PAGES, symbol=SYM, titles=(FILING,), news=news, quarter=q_copy
    )
    assert not other["matches"]["profit"]["match"]
    packet = {"sources": [{"checks": other}, {"checks": notice}]}
    c = data["center"]
    decision = agent_diagnosis.opinion(
        data["stocks"][0],
        c["rows"][SYM],
        c["market"],
        c["reports"][SYM],
        q_copy,
        None,
        documents=packet,
    )
    assert decision["state"] == "UNVERIFIED" and "2,000.00" in decision["answers"][-1]
    for pages in (
        (),
        ("证券代码：000001" + FILING,),
        ("证券代码：000099另一份公告",),
        ("a" * 250001,),
    ):
        with pytest.raises(ValueError):
            document_checks.inspect(pages, symbol=SYM, titles=(FILING,), news=news, quarter=quarter)


@pytest.mark.parametrize(
    "url",
    [
        INDEX + END + "/12345678.PDF",
        INDEX + NOTICE + "/12345678.PDF?secret=123",
        INDEX + NOTICE + "/../12345678.PDF",
        "http://127.0.0.1/private",
        "https://untrusted.invalid/123456.PDF",
    ],
)
def test_only_allowlisted_dated_pdfs(url):
    with pytest.raises(ValueError):
        adapter.check_url(url, NOTICE)


def test_pinned_issuer_replay_refuses_wrong_scope_and_altered_conclusions(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    data, q, news = package()
    sources(monkeypatch)
    events = []
    sha = documents.collect(layout.reports, news, q, emit=events.append)
    assert events[-1]["failed"] == [] and len(events) == 3
    documents.attach(layout.reports, data, [sha])
    row = data["center"]["documents"][SYM]
    assert row["sha"] == sha and row["fingerprint"] == news["fingerprint"]
    with pytest.raises(ValueError):
        documents.load(layout.reports, sha, news | {"fingerprint": "d" * 64}, q)
    with pytest.raises(ValueError):
        documents.attach(layout.reports, data, [sha, sha])
    bad = read_report(layout.reports, documents.GROUP, sha)
    bad["sources"][0]["checks"]["exposures"][0]["principalLimitCny"] = "1"
    altered = save_receipt(layout.reports, documents.GROUP, bad)
    with pytest.raises(ValueError):
        documents.load(layout.reports, altered.stem, news, q)

    def fail(*args):
        raise ValueError("private error detail")

    monkeypatch.setattr(adapter, "download", fail)
    missing = documents.collect(layout.reports, news, q)
    partial = documents.load(layout.reports, missing, news, q)
    assert all(s["error"] == "FETCH" and "checks" not in s for s in partial["sources"])
    assert "private error detail" not in str(partial)


def test_document_button_reuses_local_checks_and_never_calls_model(layout, monkeypatch):
    from ashare_decision_engine.reporting import diagnosis_research

    layout.reports.mkdir(exist_ok=True, parents=True)
    data, _, news = package()
    calls = mock_api(monkeypatch)
    sources(monkeypatch)
    context = data["center"]["research"][SYM]
    monkeypatch.setattr(diagnosis_service, "last_cutoff", lambda now: DAY)
    monkeypatch.setattr(diagnosis_service, "render", lambda data, session: session.encode())
    monkeypatch.setattr(diagnosis_service, "research", lambda *args: deepcopy(context))
    monkeypatch.setattr(diagnosis_research, "research", lambda *args: deepcopy(context))
    url = "http://127.0.0.1:8753"
    path = "/local/agent/" + SYM
    app = diagnosis_service.create_center(layout, BUNDLE, data, port=8753, network=True)
    with TestClient(app, base_url=url) as client:
        auth = {
            "X-Research-Session": client.get("/").text,
            "Origin": url,
            "X-Context": context["sha"],
            "X-Titles": news["fingerprint"],
        }
        reply = client.post(path, headers={**auth, "X-Mode": "documents"}).json()
        assert reply["documents"]["sha"] == reply["history"]["documents"]
        another = client.post(path, headers={**auth, "X-Mode": "save"}).json()
        record = another["history"]
        assert reply["documents"] == another["documents"] and not calls
        assert opinions.replay(layout, record["sha"], base=data) == record
