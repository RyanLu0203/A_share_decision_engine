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


CAPTION = "证券代码：000099 证券简称：示例公司 公告编号：2024-01\n示例科技股份有限公司\n"
COLUMNS = (
    "主要会计数据和财务指标\n单位：元 币种：人民币\n"
    "项目 本报告期 本报告期比上年同期增减变动幅度(%)\n年初至报告期末 年初至报告期末比上年同期增减变动幅度(%)\n"
)
VALUES = (
    "营业收入 2.50 5.20 1,123.40 5.22\n利润总额 1 2 3 4\n"
    "归属于上市公司股\n东的净利润 8.6 -2.20 15.10 -2.30\n"
)
CONTINUED = (
    "示例科技股份有限公司\n2 / 16\n归属于上市公司股东的扣除非经常性损益的净利润\n"
    "4.20 5.50 16.54 6.20\n经营活动产生的现金流量净额 不适用 不适用 −56.00 -98.7\n"
    "基本每股收益（元/股） 0.12 0.15 0.60 0.55"
)


def check_pages(header, cells=VALUES, continuation=CONTINUED, *, legacy=False):
    _, q, news = package()
    return document_checks.inspect(
        (CAPTION + FILING + "\n" + header + cells, continuation),
        symbol=SYM,
        titles=(FILING,),
        news=news,
        quarter=q,
        legacy=legacy,
    )


def test_explicit_table_layout_preserves_page_currency_scale_and_ytd_selection():
    result = check_pages(COLUMNS)
    assert set(result["matches"]) == {"profit", "revenue", "cfo"}
    assert all(v["match"] for v in result["matches"].values())
    assert result["matches"]["cfo"] == dict(page=2, amount="-56.00", match=True)
    assert result["adjusted"] == dict(page=2, amount="16.54", yoy="6.20")
    assert check_pages(COLUMNS, legacy=True)["matches"] == {}

    restated = (
        COLUMNS.replace("单位：元", "单位：千元")
        .replace("本报告期 本报告期", "本报告期 上年同期 本报告期")
        .replace("年初至报告期末 年初至", "年初至报告期末 上年同期 年初至")
        + "调整前 调整后 调整后 调整前 调整后 调整后\n"
    )
    test = check_pages(restated, "营业收入 1 2 3 -4 102,005 105,672 84,670 -2.50\n")
    assert test["matches"] == {"revenue": dict(page=1, match=False, amount="102005000")}
    assert test["adjusted"] is None
    assert not check_pages(restated.replace("调整前", "调整后"))["matches"]


def test_integer_yuan_rows_require_percent_cells_where_header_has_no_percent():
    sz = (
        "主要会计数据和财务指标\n公司是否需追溯调整或重述以前年度会计数据：否\n单位：元\n"
        "项目 本报告期 本报告期比上年同期增减 年初至报告期末 年初至报告期末比上年同期增减\n"
    )
    text = "营业收入 500 5.23% 1,123 5.55%\n经营活动产生的现金流量净额 609 6% -56 -50%\n"
    checks = check_pages(sz, text, "")
    assert checks["matches"]["cfo"]["match"]
    assert checks["matches"]["revenue"] == dict(amount="1123", match=False, page=1)
    assert not check_pages(sz, text.replace("%", ""), "")["matches"]


@pytest.mark.parametrize(
    "header",
    [
        COLUMNS.replace("人民币", "美元"),
        COLUMNS.replace("单位：元", ""),
        COLUMNS.replace("单位：元", "单位：万元 单位：元"),
        COLUMNS.replace("年初至报告期末", "上年同期"),
        COLUMNS.replace("本报告期 本报告期", "本报告期 上年同期 本报告期"),
    ],
)
def test_ambiguous_headers_give_no_confirmation(header):
    result = check_pages(header)
    assert result["matches"] == {} and result["adjusted"] is None


@pytest.mark.parametrize(
    "text",
    [
        VALUES.replace("1,123.40", "11,23.40"),
        VALUES.replace("1,123.40", "123.40 5.50"),
        VALUES.replace("1,123.40", "1,123.40%"),
        VALUES.replace("1,123.40", "不适用"),
        VALUES.replace("1,123.40", "--"),
        VALUES + VALUES,
    ],
)
def test_malformed_or_duplicate_ytd_row_cannot_confirm_an_amount(text):
    assert "revenue" not in check_pages(COLUMNS, text)["matches"]


def test_continuation_with_a_new_unit_never_inherits_first_unit():
    result = check_pages(COLUMNS, continuation="单位：万元\n" + CONTINUED)
    assert set(result["matches"]) == {"revenue", "profit"}
    assert not result["adjusted"]


def test_exact_prefixed_index_requires_pdf_identity_and_unique_day(monkeypatch):
    _, q, news = package()
    news["name"] = "示例公司"
    period = q["period"]
    spec = dict(period=period, day=ANNOUNCED)
    url = INDEX + ANNOUNCED + "/100000005.PDF"
    record = dict(title="示例公司：" + FILING, url=url, day=ANNOUNCED)
    rows = [
        record,
        record | {"title": FILING + "摘要"},
        record | {"title": "关于更正" + FILING},
        record | {"day": "2024-10-21"},
    ]
    monkeypatch.setattr(adapter, "fetch_disclosures", lambda symbol, day: {})
    monkeypatch.setattr(adapter, "validate_disclosures", lambda data, day: rows)
    assert adapter.locate(SYM, period, ANNOUNCED) == record
    rows.append(record | {"title": "示例科技股份有限公司" + FILING})
    with pytest.raises(ValueError):
        adapter.locate(SYM, period, ANNOUNCED)
    monkeypatch.setattr(
        event_text, "pdf_pages", lambda body: (CAPTION + FILING + "\n" + COLUMNS + VALUES,)
    )
    for r in (record, rows[-1]):
        assert documents._extract(r, spec, news, q, b"pdf")["matches"]["profit"]["match"]
        with pytest.raises(ValueError):
            documents._extract(r, spec, news, q, b"pdf", legacy=True)
    for other in ("不同公司", "科技股份有限公司", "关于更正", "示例公司更正", "示例公司关于"):
        with pytest.raises(ValueError):
            documents._extract(record | {"title": other + FILING}, spec, news, q, b"pdf")
    with pytest.raises(ValueError):
        documents._extract(record, spec, news | {"name": "不同公司"}, q, b"pdf")


def test_notice_prefix_must_match_an_explicit_abbreviation_on_cover():
    _, _, news = package()
    params = dict(
        symbol=SYM,
        titles=("示例公司：对外投资公告",),
        news=news | {"name": "示例公司"},
        quarter=None,
    )
    doc = (CAPTION + "对外投资公告\n本公司保证...",)
    assert document_checks.inspect(doc, **params)["exposures"] == []
    for other in (
        doc[0].replace("示例公司", "示例公司甲"),
        doc[0].replace("000099", "000098"),
        doc[0].replace("对外投资公告", "有关对外投资公告的通知"),
    ):
        with pytest.raises(ValueError):
            document_checks.inspect((other,), **params)
    with pytest.raises(ValueError):
        document_checks.inspect(doc, **params, legacy=True)


def test_previous_version_keeps_original_replay_behavior(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    _, q, news = package()
    sources(monkeypatch)
    sha = documents.collect(layout.reports, news, q)
    current = read_report(layout.reports, documents.GROUP, sha)
    assert current["version"] == "issuer-checks.v3"
    v2 = save_receipt(layout.reports, documents.GROUP, current | {"version": "issuer-checks.v2"})
    assert documents.load(layout.reports, v2.stem, news, q)["sources"] == current["sources"]
    previous = save_receipt(
        layout.reports, documents.GROUP, current | {"version": "issuer-checks.v1"}
    )
    assert documents.load(layout.reports, previous.stem, news, q)["sources"] == current["sources"]
    unknown = save_receipt(
        layout.reports, documents.GROUP, current | {"version": "issuer-checks.v99"}
    )
    with pytest.raises(ValueError):
        documents.load(layout.reports, unknown.stem, news, q)


def test_unsupported_currency_prevents_fallback_to_inline_amounts():
    raw = REPORT_PAGES[1].replace("主要会计数据", "主要会计数据和财务指标 单位：万元 币种：美元")
    assert check_pages(raw, "", "")["matches"] == {}
    assert check_pages(raw, "", "", legacy=True)["matches"]["revenue"]["match"]
    windows = check_pages(COLUMNS, VALUES.replace("\n", "\r\n"))
    assert windows["matches"]["profit"]["match"]
