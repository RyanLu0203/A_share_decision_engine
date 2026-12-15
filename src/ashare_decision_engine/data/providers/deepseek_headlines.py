"""Single explicit DeepSeek request for public titles, without browser credentials."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

from ashare_decision_engine.data.providers.common import unique_json_fields
from ashare_decision_engine.data.providers.local_secrets import local_secret

ENDPOINT = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-flash"
LIMIT = 1600
SERVICE = "cn.local.ashare-diagnosis.deepseek"
ACCOUNT = "DEEPSEEK_API_KEY"


def credential(repo: Path | None) -> str:
    key = local_secret(repo, ACCOUNT) if repo else os.environ.get(ACCOUNT)
    if not key and sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("no keychain access") from None
        if result.returncode == 0:
            try:
                key = result.stdout.decode("ascii").strip()
            except UnicodeDecodeError:
                raise ValueError("invalid keychain credential") from None
    if not key or not re.fullmatch(r"sk-[!-~]{13,509}", key):
        raise ValueError("missing DeepSeek credential")
    return key


def complete(
    payload: bytes,
    *,
    api_key: str,
    allow_paid_call: bool,
    allow_source_transmission: bool,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """No redirects, retries, tools, logs of model payloads, or response-body exceptions."""
    import httpx

    if allow_paid_call is not True or allow_source_transmission is not True or not api_key:
        raise ValueError("requires authorization")
    if len(payload) > 16000:
        raise ValueError("oversize text")
    try:
        with (
            httpx.Client(
                timeout=28, follow_redirects=False, trust_env=False, transport=transport
            ) as client,
            client.stream(
                "POST",
                ENDPOINT,
                content=payload,
                headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            ) as reply,
        ):
            if reply.status_code != 200:
                raise ValueError(f"HTTP_{reply.status_code}")
            body = bytearray()
            for block in reply.iter_bytes(chunk_size=16384):
                body.extend(block)
                if len(body) > 100_000:
                    raise ValueError("response limit exceeded")
    except httpx.HTTPError:
        raise ValueError("model transport unavailable") from None
    try:
        response = json.loads(body, object_pairs_hook=unique_json_fields)
        model = response["model"]
        if not isinstance(model, str) or not re.fullmatch(
            r"deepseek-[a-z0-9.-]{2,60}", model, re.I
        ):
            raise ValueError("invalid response metadata")
        entries = response["choices"]
        if (
            not isinstance(entries, list)
            or len(entries) != 1
            or entries[0]["finish_reason"] != "stop"
        ):
            raise ValueError("truncated response")
        message = entries[0]["message"]["content"]
        if not isinstance(message, str) or not message.strip() or len(message) > 10000:
            raise ValueError("empty response")
        usage = response.get("usage") or {}
        return dict(
            model=model,
            content=message,
            usage={
                k: usage[k]
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                if type(usage.get(k)) is int and 0 <= usage[k] <= 100000
            },
        )
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, RecursionError):
        raise ValueError("invalid model response") from None
