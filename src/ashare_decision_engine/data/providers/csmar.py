"""Bounded CSMAR classic API protocol, based on the user-supplied SDK 1.0.2.

No SDK code is vendored or executed. URLs and envelopes follow its login/query
methods; credentials never enter ProviderResult, logs, query strings or argv.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    import httpx

BASE = "https://data.csmar.com/api/"
FIELDS = ("Stkcd", "Trddt", "Opnprc", "Hiprc", "Loprc", "Clsprc", "Dnshrtrd", "Dnvaltrd")


class CsmarError(ValueError):
    """A sanitized API failure; never includes server messages or credentials."""

    def __init__(
        self, message: str, *, code: str = "CSMAR_REQUEST_FAILED", native_code: int | None = None,
    ) -> None:
        if native_code is not None and (type(native_code) is not int or native_code == 0):
            raise ValueError("native failure code must be a nonzero integer or None")
        super().__init__(message)
        self.code = code
        self.native_code = native_code


def download_unit_manual() -> bytes:
    """Fixed public vendor document; no API credential is sent to the file host."""
    import hashlib

    import httpx

    from ashare_decision_engine.data.csmar_contract import MANUAL_SHA256, MANUAL_URL

    try:
        started = time.monotonic()
        with (httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client,
              client.stream("GET", MANUAL_URL) as response):
            if response.status_code != 200:
                raise CsmarError("unit manual unavailable")
            payload = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                payload.extend(chunk)
                if len(payload) > 16_777_216 or time.monotonic() - started > 60:
                    raise CsmarError("unit manual exceeds budget")
        raw = bytes(payload)
        if not raw.startswith(b"%PDF-") or hashlib.sha256(raw).hexdigest() != MANUAL_SHA256:
            raise CsmarError("unit dictionary version changed; explicit review required")
        return raw
    except httpx.HTTPError:
        raise CsmarError("unit manual transport failed; details withheld") from None


def validate_scope(symbol: str, start: date, end: date) -> str:
    if not re.fullmatch(r"(?:60\d{4}|68[89]\d{3})\.SH|(?:00\d{4}|30\d{4})\.SZ", symbol):
        raise CsmarError("unsupported A-share symbol")
    if not 0 <= (end - start).days <= 30 or end >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise CsmarError("query must cover at most 31 past civil dates")
    return symbol[:6]


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CsmarError("duplicate response key")
        result[key] = value
    return result


class CsmarClient:
    def __init__(self, token: str = "", *, transport: httpx.BaseTransport | None = None) -> None:
        if token and (token != token.strip() or any(c.isspace() for c in token)):
            raise CsmarError("invalid credential format")
        self._token = token
        self._transport = transport

    def _call(self, endpoint: str, body: Mapping[str, object] | None = None) -> Any:
        import httpx

        headers = {"Content-Type": "application/json", "Lang": "0", "belong": "0"}
        if self._token:
            headers["Token"] = self._token
        started = time.monotonic()
        try:
            with (
                httpx.Client(
                    timeout=20, follow_redirects=False, trust_env=False, transport=self._transport
                ) as client,
                client.stream(
                    "POST" if body is not None else "GET",
                    BASE + endpoint,
                    headers=headers,
                    json=body,
                ) as response,
            ):
                if response.status_code != 200:
                    code = {
                        401: "CSMAR_AUTH_REQUIRED",
                        403: "CSMAR_ACCESS_DENIED",
                        429: "CSMAR_RATE_LIMITED",
                    }.get(response.status_code, "CSMAR_HTTP_REJECTED")
                    if response.status_code >= 500:
                        code = "CSMAR_UPSTREAM_UNAVAILABLE"
                    raise CsmarError("CSMAR HTTP request rejected", code=code)
                payload = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    payload.extend(chunk)
                    if len(payload) > 4_194_304 or time.monotonic() - started > 60:
                        raise CsmarError("CSMAR response exceeds resource budget")
            envelope = json.loads(
                payload,
                object_pairs_hook=_object,
                parse_constant=lambda _: (_ for _ in ()).throw(CsmarError("nonfinite JSON")),
            )
            if not isinstance(envelope, dict) or type(envelope.get("code")) is not int:
                raise CsmarError("invalid CSMAR response envelope")
            if envelope["code"] != 0:
                raise CsmarError(
                    "CSMAR session expired"
                    if envelope["code"] == -3004
                    else "CSMAR rejected request; check entitlement or query cooldown",
                    code="CSMAR_AUTH_REQUIRED" if envelope["code"] == -3004 else "CSMAR_REQUEST_FAILED",
                    native_code=envelope["code"],
                )
            if "data" not in envelope:
                raise CsmarError("CSMAR response missing data")
            return envelope["data"]
        except (httpx.HTTPError, json.JSONDecodeError, UnicodeError):
            raise CsmarError("CSMAR transport or response failed; details withheld") from None

    def login(self, account: str, password: str) -> str:
        if not account.strip() or not password:
            raise CsmarError("account and password required")
        data = self._call(
            "csmar-main/login",
            {
                "account": account,
                "pwd": password,
                "force": "1",
                "clientType": "5",
                "version": "1.0.2",
            },
        )
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("token"), str)
            or not data["token"]
        ):
            raise CsmarError("login returned no token")
        token: str = data["token"]
        if any(c.isspace() for c in token):
            raise CsmarError("login returned invalid token")
        self._token = token
        return token

    def databases(self) -> list[Any]:
        if not self._token:
            raise CsmarError("CSMAR login required")
        data = self._call("csmar-main/python/listDbs")
        if not isinstance(data, list):
            raise CsmarError("invalid database list")
        return data

    def query_daily(self, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
        code = validate_scope(symbol, start, end)
        if not self._token:
            raise CsmarError("CSMAR login required")
        data = self._call(
            "csmar-single/pythonQuery/query",
            {
                "table": "TRD_Dalyr",
                "columns": list(FIELDS),
                "condition": f"Stkcd='{code}'",
                "startTime": start.isoformat(),
                "endTime": end.isoformat(),
            },
        )
        rows = data.get("previewDatas") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows or len(rows) > 31:
            raise CsmarError("empty or invalid daily response; completeness not proven")
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(FIELDS):
                raise CsmarError("CSMAR daily schema mismatch")
            if str(row["Stkcd"]).zfill(6) != code:
                raise CsmarError("CSMAR symbol scope mismatch")
            try:
                day = date.fromisoformat(str(row["Trddt"]))
            except ValueError:
                raise CsmarError("invalid provider trade date") from None
            if not start <= day <= end:
                raise CsmarError("CSMAR date scope mismatch")
        return rows

    def daily_fields(self) -> list[dict[str, Any]]:
        """One fixed-table metadata request; names/types alone do not attest units."""
        if not self._token:
            raise CsmarError("CSMAR login required")
        data = self._call("csmar-main/python/listFields?table=TRD_Dalyr")
        if not isinstance(data, list) or not 0 < len(data) <= 500 or not all(
            isinstance(row, dict) for row in data
        ):
            raise CsmarError("invalid daily field dictionary")
        return data

    def daily_count(self, symbol: str, start: date, end: date) -> int:
        """Bounded source count, not an independent exchange-calendar count."""
        code = validate_scope(symbol, start, end)
        if not self._token:
            raise CsmarError("CSMAR login required")
        data = self._call("csmar-single/pythonQuery/getDataCount", {
            "table": "TRD_Dalyr", "columns": list(FIELDS),
            "condition": f"Stkcd='{code}'", "startTime": start.isoformat(),
            "endTime": end.isoformat(),
        })
        if type(data) is not int or not 0 <= data <= 31:
            raise CsmarError("invalid bounded daily count")
        return data
