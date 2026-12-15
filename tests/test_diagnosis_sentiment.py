"""Model isolation, adversarial evidence, receipt integrity and local-only consent."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from ashare_decision_engine.data.providers import deepseek_headlines as deepseek
from ashare_decision_engine.features.diagnosis_headlines import headlines
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.headline_sentiment import classify
from ashare_decision_engine.interfaces import diagnosis_service as service
from ashare_decision_engine.orchestration import diagnosis_sentiment as analysis
from test_diagnosis_research import DAY, END, SYM, real
from test_public_research import layout as layout

APPROVED = dict(allow_source_transmission=True, allow_paid_call=True)


def batch():
    source = dict(
        day=END,
        symbol=SYM,
        observations={
            "sina_news": [
                dict(
                    media="示例",
                    url=f"https://finance.sina.com.cn/{k}.html",
                    title=f"示例公司{title}",
                    time=f"2025-01-{20 - k}T11:30:00+08:00",
                )
                for k, title in enumerate(("取得新订单", "发布供货进展公告"))
            ]
        },
    )
    return headlines(source, "示例公司", None)


def answer():
    return {
        "items": [
            {"id": 1, "event": 1, "topic": "经营", "label": "正向", "quote": "取得新订单"},
            {"id": 2, "event": 1, "topic": "经营", "label": "中性", "quote": "供货进展公告"},
        ]
    }


def result():
    return dict(
        content=json.dumps(answer(), ensure_ascii=False),
        model="deepseek-flash",
        usage={"total_tokens": 15},
    )


def test_cited_spans_grouped_events_and_zero_weight():
    report = classify(batch(), result()["content"])
    assert report["events"] == 1 and report["counts"]["不确定"] == 1 and report["weight"] == 0


@pytest.mark.parametrize(
    "substitution",
    [
        dict(id=1),
        dict(id=False),
        dict(id=9),
        dict(quote="未见原文"),
        dict(quote=""),
        dict(topic="买入"),
        dict(event=3),
        dict(event=True),
        dict(weight=1),
        dict(label="看多"),
    ],
)
def test_foreign_claims_cannot_pass(substitution):
    data = answer()
    data["items"][1].update(substitution)
    with pytest.raises(ValueError):
        classify(batch(), json.dumps(data))


@pytest.mark.parametrize(
    "payload", ['{"items":[]}', "null", '{"items":[], "items":[]}', "  ", "not JSON"]
)
def test_bad_envelope_refused(payload):
    with pytest.raises(ValueError):
        classify(batch(), payload)


def test_authorization_required_before_any_secret_or_http(layout, monkeypatch):
    def stop(*args, **kwargs):
        pytest.fail("no credentials or transport")

    monkeypatch.setattr(deepseek, "credential", stop)
    monkeypatch.setattr(deepseek, "complete", stop)
    for paid, share in [(False, False), (True, False), (False, True)]:
        with pytest.raises(ValueError):
            analysis.analyze(
                layout, batch(), repo=None, allow_paid_call=paid, allow_source_transmission=share
            )
    with pytest.raises(ValueError):
        analysis.analyze(layout, batch() | {"items": []}, repo=None, **APPROVED)


def test_payload_is_minimal_and_never_requests_tools():
    raw = analysis.request_body(batch())
    body = json.loads(raw)
    assert body["max_tokens"] == 1600 and body["response_format"] == {"type": "json_object"}
    assert not body["stream"] and "tools" not in body
    sent = json.loads(body["messages"][1]["content"])
    assert set(sent) == {"symbol", "name", "items"}
    assert not any(
        k in raw for k in (b"Authorization", b"holdings", b"portfolio", b"https://", b"sha256")
    )
    assert all(set(r) == {"id", "time", "kind", "title"} for r in sent["items"])


def test_one_bounded_post_and_no_echo():
    calls = []

    def accepted(request):
        assert str(request.url) == deepseek.ENDPOINT and request.method == "POST"
        calls.append(request.url)
        return httpx.Response(
            200,
            json=dict(
                choices=[dict(finish_reason="stop", message=dict(content=result()["content"]))],
                model="deepseek-flash",
                usage=dict(total_tokens=15, unsafe="not applicable"),
            ),
        )

    assert (
        deepseek.complete(
            analysis.request_body(batch()),
            api_key="synthetic",
            **APPROVED,
            transport=httpx.MockTransport(accepted),
        )
        == result()
    )
    assert len(calls) == 1

    def redirect(request):
        calls.append(request.url)
        return httpx.Response(
            307, headers={"location": "https://example.invalid/"}, content=b"never show"
        )

    with pytest.raises(ValueError, match="HTTP_307"):
        deepseek.complete(
            b"{}", api_key="synthetic", **APPROVED, transport=httpx.MockTransport(redirect)
        )
    assert len(calls) == 2
    with pytest.raises(ValueError, match="invalid model response"):
        deepseek.complete(
            b"{}",
            api_key="synthetic",
            **APPROVED,
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, json={"model": "deepseek-flash", "choices": [{"finish_reason": "length"}]}
                )
            ),
        )
    with pytest.raises(ValueError, match="limit"):
        deepseek.complete(
            b"{}",
            api_key="synthetic",
            **APPROVED,
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 100001)),
        )


def test_offline_replay_and_failure_receipts_are_bound_to_public_titles(layout, monkeypatch):
    layout.reports.mkdir(exist_ok=True, parents=True)
    original = batch()
    monkeypatch.setattr(deepseek, "credential", lambda repo: "fixture-private-sentinel")
    monkeypatch.setattr(deepseek, "complete", lambda *a, **k: result())
    receipt = analysis.analyze(layout, original, repo=None, **APPROVED)
    assert all(receipt[k] is False for k in PERMISSIONS)
    assert receipt == analysis.replay_sentiment(layout, original, receipt["sha"])
    assert "fixture-private-sentinel" not in json.dumps(receipt)
    changed = deepcopy(original)
    changed["items"][0]["title"] = "示例公司其他事项"
    with pytest.raises(ValueError):
        analysis.replay_sentiment(layout, changed, receipt["sha"])
    monkeypatch.setattr(deepseek, "complete", lambda *a, **k: result() | {"content": "malformed"})
    invalid = analysis.analyze(layout, original, repo=None, **APPROVED)
    assert invalid["error"] == "VALIDATION" and "result" not in invalid
    with pytest.raises(ValueError):
        analysis.replay_sentiment(layout, original, invalid["sha"])

    def bad(*args, **kwargs):
        raise ValueError("private-sentinel")

    monkeypatch.setattr(deepseek, "credential", bad)
    denied = analysis.analyze(layout, original, repo=None, **APPROVED)
    assert denied["error"] == "CREDENTIAL" and "private-sentinel" not in json.dumps(denied)


def test_only_local_confirmed_matching_batch_can_call_one_time(layout, monkeypatch):
    data = real()
    data["center"]["through"] = END
    secret = []
    packet = dict(symbol=SYM, news=batch(), sha="c" * 64, day=END, **PERMISSIONS)

    def context(*args):
        yield dict(stage="PREVIEW", kind="day", provider="sina_day", symbol=SYM)
        yield dict(stage="FINAL", symbol=SYM, receipt=packet["sha"], attempts=[{"error": None}])

    def mock_model(layout, news, **options):
        assert options == {"repo": None, **APPROVED} and news == batch()
        secret.append("called")
        return {"result": {"weight": 0}, **PERMISSIONS}

    monkeypatch.setattr(service, "render", lambda data, session: session.encode())
    monkeypatch.setattr(service, "collect_context", context)
    monkeypatch.setattr(service, "research", lambda *args: deepcopy(packet))
    monkeypatch.setattr(service, "last_cutoff", lambda now: DAY)
    monkeypatch.setattr(analysis, "analyze", mock_model)
    url = "http://127.0.0.1:8501"
    app = service.create_center(layout, "x", data, port=8501, network=True)
    path = "/local/context/" + SYM
    paid = "/local/sentiment/" + SYM
    with TestClient(app, base_url=url) as client:
        auth = {"X-Research-Session": client.get("/").text, "Origin": url}
        consent = {
            **auth,
            "X-Consent": "paid-public-titles-v1",
            "X-Context": packet["sha"],
            "X-Titles": batch()["fingerprint"],
        }
        assert client.post(path).status_code == 403
        assert client.post(paid, headers=auth).status_code == 403
        assert client.post(paid, headers=consent).status_code == 409
        recs = client.post(path, headers=auth).text.splitlines()
        assert json.loads(recs[0])["stage"] == "PREVIEW"
        assert json.loads(recs[-1])["research"]["news"] == batch()
        assert not secret
        for key, val, status in [
            ("X-Context", "expired", 409),
            ("X-Titles", "x", 409),
            ("Origin", "https://elsewhere", 403),
            ("X-Consent", "", 403),
            ("Sec-Fetch-Site", "cross-site", 403),
        ]:
            assert client.post(paid, headers=consent | {key: val}).status_code == status
        assert not secret
        for _ in range(2):
            response = client.post(paid, headers=consent, json={"prompt": "never forward"})
            assert response.status_code == 200 and response.json()["result"]["weight"] == 0
        assert len(secret) == 1
        assert (
            client.post(path, headers={**auth, "X-Rebind": "1"}).json()["research"]["sentiment"][
                "result"
            ]["weight"]
            == 0
        )
        monkeypatch.setattr(service, "last_cutoff", lambda now: date(2025, 1, 22))
        assert client.post(paid, headers=consent).status_code == 409
        assert len(secret) == 1


def test_credential_lookup_is_local_only_and_does_not_retry_on_denial(tmp_path, monkeypatch):
    monkeypatch.setattr(deepseek, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.delenv(deepseek.ACCOUNT, raising=False)
    calls = []
    synthetic = "sk-" + "x" * 16

    def read(args, **kwargs):
        calls.append(args)
        assert args[0] == "/usr/bin/security" and args[-1] == "-w"
        assert deepseek.ACCOUNT in args and deepseek.SERVICE in args
        assert kwargs["stderr"] == deepseek.subprocess.DEVNULL
        assert kwargs["stdout"] == deepseek.subprocess.PIPE
        assert kwargs["timeout"] == 120
        return SimpleNamespace(returncode=0, stdout=(synthetic + "\n").encode())

    monkeypatch.setattr(deepseek.subprocess, "run", read)
    assert deepseek.credential(tmp_path) == synthetic
    assert len(calls) == 1
    monkeypatch.setenv(deepseek.ACCOUNT, synthetic + "y")
    assert deepseek.credential(tmp_path) == deepseek.credential(None) == synthetic + "y"
    assert len(calls) == 1
    monkeypatch.delenv(deepseek.ACCOUNT)

    def timeout(args, **kwargs):
        calls.append(args)
        raise deepseek.subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(deepseek.subprocess, "run", timeout)
    with pytest.raises(ValueError, match="no keychain access"):
        deepseek.credential(tmp_path)
    assert len(calls) == 2
    monkeypatch.setattr(deepseek.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    with pytest.raises(ValueError, match="missing DeepSeek credential"):
        deepseek.credential(tmp_path)
    monkeypatch.setattr(
        deepseek.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=synthetic.encode() + b"\xff"),
    )
    with pytest.raises(ValueError, match="invalid keychain credential"):
        deepseek.credential(tmp_path)
    monkeypatch.setattr(deepseek, "sys", SimpleNamespace(platform="linux"))
    with pytest.raises(ValueError, match="missing DeepSeek credential"):
        deepseek.credential(tmp_path)


def test_duplicate_transport_fields_and_unapproved_calls_are_rejected():
    calls = []

    def answer(request):
        calls.append(request.url)
        return httpx.Response(
            200,
            content=b'{"model":"deepseek-flash","model":"deepseek-flash","choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}',
        )

    transport = httpx.MockTransport(answer)
    for flag in APPROVED:
        with pytest.raises(ValueError, match="requires authorization"):
            deepseek.complete(
                b"{}", api_key="synthetic", transport=transport, **(APPROVED | {flag: False})
            )
    with pytest.raises(ValueError, match="oversize text"):
        deepseek.complete(b"x" * 16001, api_key="synthetic", transport=transport, **APPROVED)
    assert not calls
    with pytest.raises(ValueError, match="invalid model response"):
        deepseek.complete(b"{}", api_key="synthetic", transport=transport, **APPROVED)
    assert len(calls) == 1
