"""Synthetic envelopes preserve numeric diagnostics without server text or retries."""

from __future__ import annotations

import json

import httpx
import pytest

from ashare_decision_engine.data.providers.csmar import CsmarClient, CsmarError


@pytest.mark.parametrize("native_code", [-3004, -2404, -1, 1, 42, 2**63, -(2**63)])
def test_native_integer_rejection_is_retained_without_guessing_its_meaning(native_code):
    requests = []

    def response(request):
        requests.append(request)
        return httpx.Response(200, json={
            "code": native_code, "msg": "synthetic-private-message",
            "account": "synthetic-private-account", "password": "synthetic-private-password",
            "token": "synthetic-private-token", "data": {"secret": "synthetic-private-data"},
        })

    with pytest.raises(CsmarError) as caught:
        CsmarClient("synthetic-private-token", transport=httpx.MockTransport(response)).databases()
    error = caught.value
    assert len(requests) == 1
    assert type(error.native_code) is int and error.native_code == native_code
    assert error.code == ("CSMAR_AUTH_REQUIRED" if native_code == -3004 else "CSMAR_REQUEST_FAILED")
    rendered = str(error) + repr(error) + repr(error.args) + json.dumps(vars(error))
    assert "synthetic-private" not in rendered
    assert set(vars(error)) == {"code", "native_code"}
    # A numeric diagnostic does not declare a quota amount or a recovery deadline.
    assert not hasattr(error, "retry_after") and not hasattr(error, "quota_remaining")


@pytest.mark.parametrize("native_code", [True, False, 0, 1.0, "-2404", "", [], {}])
def test_native_error_attribute_rejects_nonnumeric_or_success_values(native_code):
    with pytest.raises(ValueError, match="native failure code must be"):
        CsmarError("generic local failure", native_code=native_code)


@pytest.mark.parametrize("payload", [
    b'{"code":true,"msg":"synthetic-private"}',
    b'{"code":"-2404","msg":"synthetic-private"}',
    b'{"code":-2404.0,"msg":"synthetic-private"}',
    b'{"code":-2404,"code":-3004,"msg":"synthetic-private"}',
    b'{"code":0,"data":NaN}',
    b'{"code":0}',
])
def test_malformed_envelopes_never_get_a_native_failure_diagnostic(payload):
    requests = []

    def response(request):
        requests.append(request)
        return httpx.Response(200, content=payload)

    with pytest.raises(CsmarError) as caught:
        CsmarClient("synthetic-token", transport=httpx.MockTransport(response)).databases()
    assert caught.value.native_code is None
    assert len(requests) == 1 and "synthetic-private" not in str(caught.value)


@pytest.mark.parametrize("status", [302, 401, 403, 429, 503])
def test_http_rejections_do_not_parse_or_reclassify_the_body_native_code(status):
    requests = []

    def response(request):
        requests.append(request)
        return httpx.Response(status, json={"code": -3004, "message": "synthetic-private"})

    with pytest.raises(CsmarError) as caught:
        CsmarClient("synthetic-token", transport=httpx.MockTransport(response)).databases()
    assert caught.value.native_code is None
    assert len(requests) == 1 and "synthetic-private" not in str(caught.value)


def test_transport_failure_has_no_fabricated_native_code_or_retry():
    requests = []

    def response(request):
        requests.append(request)
        raise httpx.ReadTimeout("synthetic-private")

    with pytest.raises(CsmarError) as caught:
        CsmarClient("synthetic-token", transport=httpx.MockTransport(response)).databases()
    assert caught.value.native_code is None
    assert len(requests) == 1 and "synthetic-private" not in str(caught.value)


def test_success_and_existing_local_error_construction_remain_compatible():
    client = CsmarClient("synthetic-token", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"code": 0, "data": []}),
    ))
    assert client.databases() == []
    error = CsmarError("generic local failure")
    assert error.code == "CSMAR_REQUEST_FAILED" and error.native_code is None
