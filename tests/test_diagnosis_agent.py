"""Four logical roles share one bounded request. No credentials or network in these tests."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.data.providers import deepseek_headlines as deepseek
from ashare_decision_engine.features import agent_diagnosis as gate
from ashare_decision_engine.features import event_research as events
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.interfaces import diagnosis_service as service
from ashare_decision_engine.orchestration import diagnosis_agent as engine
from ashare_decision_engine.reporting import diagnosis_opinions as opinions
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_diagnosis_research import DAY, END, SYM, real
from test_diagnosis_sentiment import APPROVED, answer, batch, result
from test_public_research import layout as layout

AT = "2025-01-22T11:02:03+08:00"
BUNDLE = "b" * 64


def fixture():
    data = deepcopy(real())
    data["date"] = "2024-12-31"
    c = data["center"]
    c.update(observed=AT, through=END)
    c["research"] = {
        SYM: dict(symbol=SYM, day=END, observed=AT, sha="c" * 64, news=batch(), **PERMISSIONS)
    }
    c["market"].update(score=63, breadth20=55, cn=2)
    c["rows"][SYM].update(tech={"return20": -1.12, "return60": 0}, valuation=83, private="secret")
    c["reports"][SYM].update(
        gaps=[],
        state="PAPER",
        activity={"netShare": None, "marginChange": -0.8},
        timing={"score": None, "low": 66, "high": 72},
    )
    q = dict(
        points=[{"issues": []}],
        issues=[],
        period="2024-09-30",
        complete=True,
        pe=10,
        pb=1.2,
        yoy={"revenue": 4.5, "profit": -7.1, "cfo": -82},
    )
    c["quarterly"] = {"rows": {SYM: q}}
    return data


def response():
    return dict(
        **answer(),
        support=["REV"],
        counter=["NP"],
        events=[
            {
                "event": 1,
                "novelty": "新增披露",
                "importance": "一般线索",
                "horizon": "短期",
                "channels": ["收入", "利润"],
                "risks": ["客户集中"],
                "follow": ["订单金额"],
            }
        ],
    )


def mock_api(monkeypatch):
    calls = []

    def complete(payload, **options):
        assert options == dict(api_key="synthetic", **APPROVED)
        calls.append(payload)
        return result() | {"content": json.dumps(response(), ensure_ascii=False)}

    monkeypatch.setattr(deepseek, "credential", lambda repo: "synthetic")
    monkeypatch.setattr(deepseek, "complete", complete)
    return calls


def facts():
    return events.background(fixture(), SYM)


def test_public_projection_and_restricted_citations():
    request = engine.request_body(batch(), facts())
    assert all(
        k not in request for k in (b"https://", b"secret", b"private", b"timing", b"valuation")
    )
    item = json.loads(request)
    assert item["response_format"] == {"type": "json_object"} and item["max_tokens"] == 3600
    payload = json.loads(item["messages"][1]["content"])
    assert set(payload) == {"name", "symbol", "items", "facts"}
    assert set(payload["items"][0]) == {"title", "id", "kind", "source", "media", "time"}
    assert set(facts()["positive"]) == {"REV"} and set(facts()["adverse"]) == {"NP", "R20", "OCF"}
    with pytest.raises(ValueError):
        engine.request_body(batch(), facts() | {"closeDay": "2001-01-01"})
    data = fixture()
    data["center"]["rows"][SYM]["tech"]["return20"] = float("nan")
    with pytest.raises(ValueError):
        events.background(data, SYM)
    invalid = facts()
    invalid["positive"]["extra"] = "internal"
    with pytest.raises(ValueError):
        engine.request_body(batch(), invalid)
    changed = batch()
    changed["items"][0]["media"] = "https://example.invalid"
    with pytest.raises(ValueError):
        engine.request_body(changed, facts())
    raw = events.checked(batch(), facts(), json.dumps(response()))
    assert raw == response()
    group = events.interpret(batch(), raw)[0]
    assert group["label"] == "不确定" and group["references"] == [1, 2]
    assert not group["verifiedImpact"] and "毛利承压" in group["risks"]


@pytest.mark.parametrize(
    "patch",
    [
        {"novelty": "超预期"},
        {"importance": "增加10亿"},
        {"event": True},
        {"event": 2},
        {"risks": ["客户集中", "客户集中"]},
        {"channels": []},
        {"follow": ["买入"]},
        {"horizon": "明日涨停"},
        {"weight": 1},
        {"channels": ["不明确", "收入"]},
    ],
)
def test_event_claims_fail_closed(patch):
    obj = response()
    obj["events"][0].update(patch)
    with pytest.raises(ValueError):
        events.checked(batch(), facts(), json.dumps(obj))


@pytest.mark.parametrize(
    "patch",
    [
        {"events": []},
        {"events": None},
        {"counter": ["REV"]},
        {"support": ["FORECAST"]},
        {"counter": ["NP", "R20", "OCF"]},
        {"order": "BUY"},
        {"items": []},
    ],
)
def test_model_scope_is_closed(patch):
    with pytest.raises(ValueError):
        events.checked(batch(), facts(), json.dumps(response() | patch))


def test_supply_rumor_and_local_checklist():
    news = batch()
    obj = response()
    obj["items"][1]["label"] = "正向"
    news["items"][1]["title"] = "示例公司持续供货进展公告"
    event = events.interpret(news, obj)[0]
    assert (
        event["novelty"] == "进展"
        and "新增订单" in event["caution"]
        and "分部收入" in event["follow"]
    )
    assert event["importance"] == "一般线索" and "无法判断" in event["expectation"]
    news["items"][0]["title"] = "市场传闻取得新订单"
    assert events.interpret(news, obj)[0]["label"] == "不确定"
    old = dict(
        result=obj,
        sha="e" * 64,
        symbol=SYM,
        fingerprint=news["fingerprint"],
        model="fixture",
        completed=AT,
    )
    local = events.local_review(news, old, facts())
    assert local["mode"] == "LOCAL_CHECKLIST" and local["weight"] == 0
    with pytest.raises(ValueError):
        events.local_review(news, old | {"symbol": "600001.SH"}, facts())


def test_credential_failure_does_not_claim_then_reuse_across_restarts(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    calls = mock_api(monkeypatch)
    with pytest.raises(ValueError):
        engine.study(layout, batch(), facts(), repo=None, **(APPROVED | {"allow_paid_call": False}))
    with monkeypatch.context() as local:

        def missing(*_):
            raise ValueError("unavailable")

        local.setattr(deepseek, "credential", missing)
        failed = engine.study(layout, batch(), facts(), repo=None, **APPROVED)
        assert failed["error"] == "CREDENTIAL" and not calls
        assert not (layout.reports / engine._CLAIMS).exists()
    one = engine.study(layout, batch(), facts(), repo=None, **APPROVED)
    assert one == engine.study(layout, batch(), facts(), repo=None, **APPROVED)
    assert len(calls) == 1 and len(one["groups"]) == 1 and one["weight"] == 0
    assert all(one[k] is False for k in PERMISSIONS)
    assert "synthetic" not in json.dumps(one)
    changed = facts()
    changed["positive"]["REV"] = "different amount"
    with pytest.raises(ValueError):
        engine.replay(layout, batch(), changed, one["sha"])
    fake = read_report(layout.reports, engine.GROUP, one["sha"])
    fake["result"]["items"][0]["quote"] = "虚构的数字"
    sha = save_receipt(layout.reports, engine.GROUP, fake).stem
    with pytest.raises(ValueError):
        engine.replay(layout, batch(), facts(), sha)


def test_concurrent_paid_attempts_or_lost_response_never_retry(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    barrier = Barrier(2)
    count = []

    def key(repo):
        barrier.wait(timeout=5)
        return "fixture"

    def timeout(*args, **kwargs):
        count.append(True)
        raise ValueError("private string")

    monkeypatch.setattr(deepseek, "credential", key)
    monkeypatch.setattr(deepseek, "complete", timeout)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(engine.study, layout, batch(), facts(), repo=None, **APPROVED)
            for _ in range(2)
        ]
        assert {j.result()["error"] for j in jobs} == {"PENDING", "TRANSPORT"}
    assert engine.study(layout, batch(), facts(), repo=None, **APPROVED)["error"] == "TRANSPORT"
    assert len(count) == 1


def test_risk_has_the_last_word_independent_of_model():
    data = fixture()
    c = data["center"]
    s = data["stocks"][0]
    q = c["quarterly"]["rows"][SYM]
    r = c["reports"][SYM]
    args = (s, c["rows"][SYM], c["market"], r, q)
    news = {"sha": "a" * 64, "groups": [{"label": "正向"}] * 8, "state": "PAPER", "weight": 100}
    assert gate.opinion(*args, None)["state"] == gate.opinion(*args, news)["state"] == "PAPER"
    for reason, state in [
        ("NEGATIVE_CFO", "WAIT"),
        ("NONPOSITIVE_PROFIT", "WAIT"),
        ("INCOMPARABLE", "UNVERIFIED"),
        ("NONPOSITIVE_EQUITY", "VETO"),
    ]:
        q["issues"] = [reason]
        decision = gate.opinion(*args, news)
        assert decision["state"] == state and decision["newsWeight"] == 0
        assert len(decision["answers"]) == 5 and decision["challenges"]
    q["issues"] = []
    assert gate.risk(r, None)["state"] == "UNVERIFIED"
    assert gate.risk(r, q, {"status": "CONFLICT"})["state"] == "UNVERIFIED"
    conflict = dict(sources=[dict(checks=dict(matches={"profit": {"match": False}}))])
    assert gate.risk(r, q, documents=conflict)["state"] == "UNVERIFIED"
    assert gate.risk(r | {"state": "VETO"}, None, documents=conflict)["state"] == "VETO"
    assert gate.risk(r | {"state": "WATCH"}, q)["state"] == "WATCH"
    assert gate.risk(r | {"state": "SPECIAL"}, q)["state"] == "UNVERIFIED"
    with pytest.raises(ValueError):
        gate.risk(r | {"state": "BUY"}, q)


def test_agent_session_consent_record_and_replay(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    data = fixture()
    packet = data["center"]["research"][SYM]
    calls = mock_api(monkeypatch)
    monkeypatch.setattr(service, "last_cutoff", lambda now: DAY)
    monkeypatch.setattr(service, "render", lambda data, session: session.encode())
    monkeypatch.setattr(service, "research", lambda *args: deepcopy(packet))
    from ashare_decision_engine.reporting import diagnosis_research

    monkeypatch.setattr(diagnosis_research, "research", lambda *args: deepcopy(packet))
    url = "http://127.0.0.1:8768"
    path = "/local/agent/" + SYM
    app = service.create_center(layout, BUNDLE, data, port=8768, network=True)
    with TestClient(app, base_url=url) as client:
        auth = {
            "X-Research-Session": client.get("/").text,
            "Origin": url,
            "X-Context": packet["sha"],
            "X-Titles": batch()["fingerprint"],
        }

        def submit(mode, **more):
            return client.post(path, headers={**auth, "X-Mode": mode, **more})

        assert client.post(path).status_code == 403
        assert submit("preview", Origin="https://example.invalid").status_code == 403
        assert submit("other").status_code == 400
        assert submit("paid").status_code == 403
        assert submit("preview", **{"X-Titles": "a" * 64}).status_code == 409
        approval = {"X-Consent": "paid-public-research-v1"}
        assert submit("paid", **approval).status_code == 409
        view = submit("preview").json()
        assert view["external"] is False and view["previous"] is None and not calls
        assert submit("save").json()["history"]["eventReceipt"] is None and not calls
        approval["X-Request"] = view["request"]
        first = submit("paid", **approval).json()
        again = submit("paid", **approval).json()
        assert first["model"] == again["model"] and len(calls) == 1
        previous = submit("preview").json()["previous"]
        assert previous["error"] is None and previous["sha"] == first["model"]["sha"]
        assert previous["usage"] == first["model"]["usage"]
        assert "result" not in previous and len(calls) == 1
        history = submit("history").json()["history"]
        assert len(history) == 3
        for item in history:
            assert opinions.replay(layout, item["sha"], base=data) == item
        forged = read_report(layout.reports, opinions.GROUP, history[0]["sha"])
        forged["result"]["newsWeight"] = 0.1
        sha = save_receipt(layout.reports, opinions.GROUP, forged).stem
        with pytest.raises(ValueError):
            opinions.replay(layout, sha, base=data)


@pytest.mark.parametrize(
    ("code", "item", "part", "change"),
    [
        ("JSON", None, "json", '{"secret":3,"secret":1}'),
        ("FIELDS", None, "", {"secret": "forbidden"}),
        ("HEADLINES", None, "", {"items": []}),
        ("TITLE_ID", None, "items", {"id": 0}),
        ("LABEL", 1, "items", {"label": "secret"}),
        ("EVENT_ID", 1, "items", {"event": 2}),
        ("QUOTE", 1, "items", {"quote": "sensitive private content"}),
        ("GROUPS", None, "", {"events": []}),
        ("EVENT", None, "events", {"novelty": "secret"}),
        ("OPTIONS", None, "events", {"risks": ["secret"]}),
        ("CHANNELS", None, "events", {"channels": ["收入", "不明确"]}),
        ("METRICS", None, "", {"support": ["secret"]}),
    ],
)
def test_rejected_text_never_persisted_or_retried(layout, monkeypatch, code, item, part, change):
    layout.reports.mkdir(exist_ok=True, parents=True)
    payload = response()
    if part == "json":
        text = change
    else:
        (payload[part][0] if part else payload).update(change)
        text = json.dumps(payload)
    monkeypatch.setattr(deepseek, "credential", lambda _: "synthetic")
    monkeypatch.setattr(deepseek, "complete", lambda *a, **k: result() | {"content": text})
    failed = engine.study(layout, batch(), facts(), repo=None, **APPROVED)
    assert failed["error"] == "VALIDATION" and "result" not in failed
    assert failed["validation"] == {"code": code, "title": item}
    raw = json.dumps(read_report(layout.reports, engine.GROUP, failed["sha"]))
    for token in ("secret", "sensitive private content", "synthetic", "forbidden"):
        assert token not in raw

    def deny(*args, **kwargs):
        pytest.fail("no keychain or provider needed for cached failures")

    monkeypatch.setattr(deepseek, "credential", deny)
    monkeypatch.setattr(deepseek, "complete", deny)
    assert engine.study(layout, batch(), facts(), repo=None, **APPROVED) == failed
    preview = engine.prior_submission(layout, batch(), facts())
    assert preview["validation"] == failed["validation"] and preview["usage"]["total_tokens"] == 15
    assert preview["sha"] == failed["sha"]


def test_preview_recognizes_an_interrupted_claim_without_reading_credentials(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)

    def deny(*args, **kwargs):
        pytest.fail("preview tried to access an external service")

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    assert engine.prior_submission(layout, batch(), facts()) is None
    monkeypatch.setattr(deepseek, "credential", lambda _: "synthetic")
    monkeypatch.setattr(deepseek, "complete", interrupted)
    with pytest.raises(KeyboardInterrupt):
        engine.study(layout, batch(), facts(), repo=None, **APPROVED)
    monkeypatch.setattr(deepseek, "credential", deny)
    monkeypatch.setattr(deepseek, "complete", deny)
    assert engine.prior_submission(layout, batch(), facts()) == {"error": "PENDING"}


def test_reject_cross_source_links_with_public_index_only():
    from ashare_decision_engine.features.research_validation import RejectedEvidence

    news = batch()
    news["items"][1]["kind"] = "notice"
    with pytest.raises(RejectedEvidence) as err:
        events.checked(news, facts(), json.dumps(response()))
    assert err.value.title == 2 and err.value.issue == "SOURCE"
