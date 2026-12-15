"""Immutable public titles only. Preserve the date precision and reject late evidence."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any
from unicodedata import normalize
from urllib.parse import urlsplit

from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

type Row = dict[str, Any]
SH = timezone(timedelta(hours=8))
POLICY = "headline-shanghai-close.v1"
MAX_TITLES = 8
WINDOW_DAYS = 7
SIMILARITY = 0.78


def _url(value: str, provider: str) -> bool:
    hosts = {"sina_news": "finance.sina.com.cn", "cninfo": "static.cninfo.com.cn"}
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.query or parts.fragment or not parts.path.startswith("/"):
        return False
    if provider in hosts:
        return parts.netloc == hosts[provider]
    return provider == "eastmoney_news" and bool(
        re.fullmatch(r"[a-z]+\.eastmoney\.com", parts.netloc)
    )


def _headline(text: str) -> bool:
    return (
        isinstance(text, str)
        and text.isprintable()
        and 3 <= len(text) <= 200
        and not re.search(r"sk-[a-zA-Z0-9_-]{10,}|https?://|[\x00-\x1f<>]", text, re.I)
    )


def _normalized(text: str, name: str) -> str:
    # Keep signed numbers, decimal points and percentages. Amounts can also be six digits.
    cleaned = normalize("NFKC", text).lower().replace(normalize("NFKC", name).lower(), "")
    return re.sub(r"[^\w.+%\-]", "", cleaned)


def _same(a: Row, b: Row, name: str) -> bool:
    if a["url"] == b["url"]:
        return True
    if a["kind"] != b["kind"]:
        return False
    x, y = (_normalized(r["title"], name) for r in (a, b))
    if x == y and x:
        return True
    if a["time"][:10] != b["time"][:10] or a["kind"] == "notice":
        return False
    # Keep potentially contradictory figures and changes of polarity separate.
    numbers = r"[+-]?\d+(?:\.\d+)?%?"
    markers = (
        "不",
        "未",
        "否认",
        "上调",
        "下调",
        "终止",
        "取消",
        "更正",
        "增持",
        "减持",
        "增长",
        "下降",
        "盈利",
        "亏损",
        "买入",
        "卖出",
        "涨",
        "跌",
        "流入",
        "流出",
    )
    if re.findall(numbers, x) != re.findall(numbers, y) or any(
        (s in x) != (s in y) for s in markers
    ):
        return False
    return SequenceMatcher(None, x, y, autojunk=False).ratio() >= SIMILARITY


def headlines(receipt: Row, name: str, detail: Row | None) -> Row:
    day = date.fromisoformat(receipt["day"])
    start = day - timedelta(days=WINDOW_DAYS - 1)
    close = datetime.combine(day, datetime.min.time(), tzinfo=SH).replace(hour=15)
    symbol = receipt["symbol"]
    candidates: list[Row] = []
    later = unknown = unrelated = 0
    for source in ("sina_news", "eastmoney_news"):
        for item in receipt["observations"].get(source, []):
            stamp = datetime.fromisoformat(item["time"])
            if stamp.utcoffset() != timedelta(hours=8):
                raise ValueError("headline timestamp not Shanghai time")
            if stamp.date() < start:
                continue
            if stamp > close:
                later += 1
                continue
            title = item["title"]
            if not _headline(title) or not _url(item["url"], source):
                continue
            if not (
                (name and name in title) or re.search(r"(?<!\d)" + symbol[:6] + r"(?!\d)", title)
            ):
                unrelated += 1
                continue
            candidates.append(
                dict(
                    kind="news",
                    source=source,
                    time=stamp.isoformat(),
                    title=title,
                    url=item["url"],
                    media=item["media"],
                    precision="time",
                )
            )
    if detail:
        if detail["symbol"] != symbol or detail["trade_date"] != receipt["day"]:
            raise ValueError("wrong disclosure scope")
        for event in detail["disclosures"] or []:
            d = date.fromisoformat(event["day"])
            if d < start:
                continue
            if d >= day:
                unknown += 1
                continue
            if _headline(event["title"]) and _url(event["url"], "cninfo"):
                candidates.append(
                    dict(
                        kind="notice",
                        source="cninfo",
                        time=event["day"],
                        title=event["title"],
                        url=event["url"],
                        media="巨潮资讯",
                        precision="date",
                    )
                )
    unique: list[Row] = []
    for r in sorted(candidates, key=lambda x: (x["time"], x["source"], x["url"]), reverse=True):
        prior = next((x for x in unique if _same(x, r, name)), None)
        if prior:
            prior["also"].append(dict(source=r["source"], url=r["url"], time=r["time"]))
        else:
            unique.append({**r, "also": []})
    # Include at least one filing when both sources produce many observations.
    selected = unique[:MAX_TITLES]
    if selected and not any(r["kind"] == "notice" for r in selected):
        notice = next((r for r in unique if r["kind"] == "notice"), None)
        if notice:
            selected[-1] = notice
    titles = [dict(id=k, **r) for k, r in enumerate(selected, 1)]
    return dict(
        version=POLICY,
        symbol=symbol,
        name=name,
        cutoff=close.isoformat(),
        start=start.isoformat(),
        items=titles,
        eligible=len(unique),
        duplicates=len(candidates) - len(unique),
        later=later,
        undated=unknown,
        unrelated=unrelated,
        hasNotices=bool(detail and detail["disclosures"] is not None),
        fingerprint=sha256_bytes(
            canonical_json_bytes([POLICY, symbol, name, close.isoformat(), titles])
        ),
    )
