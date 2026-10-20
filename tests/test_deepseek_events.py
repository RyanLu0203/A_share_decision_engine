import json
from pathlib import Path

import httpx
import pytest

from ashare_decision_engine.data.providers.deepseek_events import invoke_deepseek, replay_invocation
from ashare_decision_engine.data.providers.local_secrets import local_secret
from ashare_decision_engine.storage.event_evidence import get_artifact
from test_decision_snapshot_storage import _layout
from test_event_evidence import _response, _retain


def envelope(content: str | None = None, finish: str = "stop") -> dict:
    return {"id": "fixture-request-1", "model": "deepseek-flash",
            "choices": [{"finish_reason": finish, "message": {"content": _response().decode() if content is None else content}}]}


def test_deepseek_receipt_is_replayable_without_secrets(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    source = _retain(layout)
    requests = []
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url == "https://api.deepseek.com/chat/completions"
        assert request.headers["authorization"] == "Bearer private-test-key"
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json=envelope())
    reference = invoke_deepseek(layout=layout, source=source, api_key="private-test-key",
        allow_paid_call=True, allow_source_transmission=True, transport=httpx.MockTransport(handler))
    receipt = replay_invocation(layout, reference)
    assert len(requests) == 1
    assert b"private-test-key" not in get_artifact(layout, "model-request", receipt.request)
    assert b"private-test-key" not in get_artifact(layout, "invocation", reference)
    assert receipt.returned_model == "deepseek-flash"


@pytest.mark.parametrize("status,body", [
    (401, {"error": "private-test-key"}), (302, {}),
    (200, envelope(finish="length")), (200, envelope(content="")),
    (200, envelope(content='{"claims":[{"target_weight":1}]}')), (200, {}),
])
def test_model_failures_never_create_extraction(tmp_path: Path, status: int, body: dict) -> None:
    layout = _layout(tmp_path)
    source = _retain(layout)
    with pytest.raises(ValueError) as caught:
        invoke_deepseek(layout=layout, source=source, api_key="private-test-key",
            allow_paid_call=True, allow_source_transmission=True,
            transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body)))
    assert "private-test-key" not in str(caught.value)
    assert not (layout.root / "bronze/event_evidence/invocation").exists()


def test_authorization_precedes_all_network_and_source_io(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    source = _retain(layout)
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("unauthorized network request")
    with pytest.raises(ValueError, match="authorization"):
        invoke_deepseek(layout=layout, source=source, api_key="private-test-key",
            allow_paid_call=False, allow_source_transmission=True, transport=httpx.MockTransport(forbidden))


def test_local_credentials_never_expand_shell_or_other_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    private = tmp_path / ".env.local"
    private.write_text("DEEPSEEK_API_KEY='literal-${NO_EXPANSION}-$(no-command)'\n")
    private.chmod(0o600)
    assert local_secret(tmp_path, "DEEPSEEK_API_KEY") == "literal-${NO_EXPANSION}-$(no-command)"
    private.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        local_secret(tmp_path, "DEEPSEEK_API_KEY")
