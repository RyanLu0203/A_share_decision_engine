"""Issuer evidence. Only a CNINFO index record can identify a document to be fetched."""

from __future__ import annotations

import re
from datetime import date
from time import monotonic

from ashare_decision_engine.data.providers.public_disclosures import (
    fetch_disclosures,
    validate_disclosures,
)

MAX_BYTES = 16_777_216
_PATTERN = re.compile(
    r"https://static\.cninfo\.com\.cn/finalpage/(\d{4}-\d{2}-\d{2})/[0-9]{6,20}\.PDF"
)


def report_titles(period: str) -> tuple[str, ...]:
    end = date.fromisoformat(period)
    endings = {
        3: ("第一季度报告", "一季度报告"),
        6: ("半年度报告",),
        9: ("第三季度报告", "三季度报告"),
        12: ("年度报告",),
    }
    return tuple(f"{end.year}年{x}" for x in endings[end.month])


def locate(symbol: str, period: str, day: str) -> dict[str, str]:
    disclosed = date.fromisoformat(day)
    data = fetch_disclosures(symbol, disclosed)
    rows = validate_disclosures(data, disclosed)
    titles = report_titles(period)
    selected = [r for r in rows if r["day"] == day and "".join(r["title"].split()) in titles]
    if len(selected) != 1:
        raise ValueError("unique quarterly document not located")
    return selected[0]


def check_url(url: str, day: str) -> None:
    match = _PATTERN.fullmatch(url)
    if not match or match[1] != day or date.fromisoformat(day).isoformat() != day:
        raise ValueError("expected a dated public CNINFO PDF")


def download(url: str, day: str) -> bytes:
    import httpx

    check_url(url, day)
    end = monotonic() + 12
    payload = bytearray()
    with (
        httpx.Client(timeout=7, trust_env=False, follow_redirects=False) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("incomplete document response")
        for block in response.iter_bytes(chunk_size=65536):
            if monotonic() > end or len(payload) + len(block) > MAX_BYTES:
                raise ValueError("issuer evidence exceeds bounded request")
            payload.extend(block)
    if not payload.startswith(b"%PDF-"):
        raise ValueError("invalid document signature")
    return bytes(payload)
