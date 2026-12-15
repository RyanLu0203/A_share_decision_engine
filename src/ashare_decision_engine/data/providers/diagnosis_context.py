"""Bounded, public OHLC and headline feeds. No JS evaluation and no API keys."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from time import time_ns
from typing import Any

from ashare_decision_engine.data.providers.common import unique_json_fields
from ashare_decision_engine.data.providers.sina_quote import _BANNER, SINA_URL
from ashare_decision_engine.data.providers.tencent_quote import TENCENT_URL
from ashare_decision_engine.data.quote_review import check_scope

SINA_NEWS = (
    "https://vip.stock.finance.sina.com.cn/corp/go.php/vCB_AllNewsStock/symbol/{symbol}.phtml"
)
EM_NEWS = "https://search-api-web.eastmoney.com/search/jsonp"
ENDPOINTS = {
    "sina_day": SINA_URL,
    "tencent_day": TENCENT_URL,
    "tencent_month": TENCENT_URL,
    "tencent_year": TENCENT_URL,
    "sina_news": SINA_NEWS,
    "eastmoney_news": EM_NEWS,
}
LIMITS = {"day": 800, "month": 480, "year": 50}
MAX_BYTES = 1_048_576
type Row = dict[str, Any]


def _key(symbol: str) -> str:
    code, market = symbol.split(".")
    return market.lower() + code


def _parameters(provider: str, symbol: str, day: date, stamp: str) -> dict[str, str]:
    key = _key(symbol)
    if provider == "sina_day":
        return dict(symbol=key, scale="240", ma="no", datalen="1023")
    if provider.startswith("tencent_"):
        period = provider.split("_")[1]
        return {"param": f"{key},{period},1990-01-01,{day.isoformat()},{LIMITS[period]},"}
    if provider == "eastmoney_news":
        name = "cmsArticleWebOld"
        query = {
            "uid": "",
            "keyword": symbol[:6],
            "type": [name],
            "client": "web",
            "clientType": "web",
            "clientVersion": "curr",
            "param": {
                name: dict(
                    searchScope="default",
                    sort="default",
                    pageIndex=1,
                    pageSize=20,
                    preTag="<em>",
                    postTag="</em>",
                )
            },
        }
        return {
            "cb": "jQuery" + stamp,
            "param": json.dumps(query, separators=(",", ":")),
            "_": stamp,
        }
    return {}


def _get(provider: str, symbol: str, day: date, stamp: str) -> bytes:
    import httpx

    url = ENDPOINTS[provider].format(symbol=_key(symbol))
    headers = (
        {
            "Referer": "https://so.eastmoney.com/news/s?keyword=" + symbol[:6],
            "User-Agent": "Mozilla/5.0",
        }
        if provider == "eastmoney_news"
        else {}
    )
    with (
        httpx.Client(timeout=7, trust_env=False, follow_redirects=False) as client,
        client.stream(
            "GET", url, params=_parameters(provider, symbol, day, stamp), headers=headers
        ) as response,
    ):
        response.raise_for_status()
        raw = bytearray()
        for block in response.iter_bytes(chunk_size=32768):
            raw.extend(block)
            if len(raw) > MAX_BYTES:
                raise ValueError("oversized public context")
    if not raw:
        raise ValueError("empty public context")
    return bytes(raw)


def _price(value: object) -> float:
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8})?", str(value)) or Decimal(str(value)) <= 0:
        raise ValueError("nonpositive or malformed price")
    return float(str(value))


def _rows(raw: bytes, provider: str, key: str) -> list[list[Any]]:
    if provider == "sina_day":
        start = f"var _k_{key}=(".encode("ascii")
        body = raw.removeprefix(_BANNER).strip()
        if not body.startswith(start) or not body.endswith(b");"):
            raise ValueError("wrong symbol in daily wrapper")
        items = json.loads(body[len(start) : -2], object_pairs_hook=unique_json_fields)
        if not isinstance(items, list) or not 0 < len(items) <= 1023:
            raise ValueError("invalid daily window")
        return [[v[k] for k in ("day", "open", "close", "high", "low", "volume")] for v in items]
    period = provider.split("_")[1]
    payload = json.loads(raw, object_pairs_hook=unique_json_fields)
    if type(payload["code"]) is not int or payload["code"] != 0:
        raise ValueError("quote unavailable")
    items = payload["data"][key][period]
    if not isinstance(items, list) or not 0 < len(items) <= LIMITS[period]:
        raise ValueError("invalid history size")
    return items


def parse_bars(raw: bytes, provider: str, symbol: str, day: date) -> list[list[Any]]:
    """Return unadjusted CNY [period end, open, high, low, close]. Reject ambiguous dates."""
    period = provider.split("_")[1]
    width = {"day": 10, "month": 7, "year": 4}[period]
    result = []
    previous = ""
    for row in _rows(raw, provider, _key(symbol)):
        if not isinstance(row, list) or len(row) < 6:
            raise ValueError("wrong bar shape")
        stamp = row[0]
        d = date.fromisoformat(stamp)
        if (
            d.isoformat() != stamp
            or (period == "day" and d.weekday() > 4)
            or stamp[:width] <= previous
        ):
            raise ValueError("mixed or duplicate quote period")
        previous = stamp[:width]
        if d > day:
            if provider != "sina_day":
                raise ValueError("future bar")
            continue
        opened, close, high, low = map(_price, row[1:5])
        if not low <= min(opened, close) <= max(opened, close) <= high:
            raise ValueError("impossible candle")
        if not re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,10})?", str(row[5])):
            raise ValueError("bad trade volume")
        if Decimal(str(row[5])) > 0:
            result.append([stamp, opened, high, low, close])
    if not result or result[-1][0] != day.isoformat():
        raise ValueError("stale quote, suspended or partial response")
    return result


def _clean(text: str) -> str:
    value = " ".join(html.unescape(re.sub("<[^<>]{1,120}>", "", text)).split())
    if not value.isprintable() or len(value) > 240:
        raise ValueError("not a short public headline")
    return value


def parse_news(raw: bytes, provider: str, symbol: str, stamp: str) -> list[Row]:
    rows: list[Row] = []
    if provider == "sina_news":
        page = raw.decode("gb18030", errors="replace")
        block = re.search(r'<div class="datelist">(.*?)</div>', page, flags=re.S)
        if not block or not re.search(r"<title>[^<]*\(" + symbol[:6] + r"\)[^<]*</title>", page):
            raise ValueError("unverified Sina stock news list")
        text = html.unescape(block[1])
        items = re.findall(
            r'(\d{4}-\d\d-\d\d)\s+(\d\d:\d\d)\s+<a\s+[^>]{0,100}?href=["\'](https://finance\.sina\.com\.cn/[^"\']{1,280})["\'][^>]*>(.*?)</a>',
            text,
            re.S,
        )
        for d, t, url, title in items[:50]:
            rows.append(
                dict(time=f"{d}T{t}:00+08:00", title=_clean(title), url=url, media="新浪财经")
            )
        if not rows:
            raise ValueError("empty or changed news markup")
    else:
        wrapper = ("jQuery" + stamp + "(").encode()
        body = raw.strip().removesuffix(b";")
        if not body.startswith(wrapper) or not body.endswith(b")"):
            raise ValueError("wrong news wrapper")
        payload = json.loads(body[len(wrapper) : -1], object_pairs_hook=unique_json_fields)
        if payload["code"] != 0:
            raise ValueError("news response unavailable")
        for row in payload["result"]["cmsArticleWebOld"][:20]:
            url = row["url"].replace("http://", "https://", 1)
            if not re.fullmatch(r"https://[a-z]+\.eastmoney\.com/a/[0-9]+\.html", url):
                continue
            when = datetime.strptime(row["date"], "%Y-%m-%d %H:%M:%S")
            rows.append(
                dict(
                    time=when.isoformat() + "+08:00",
                    title=_clean(row["title"]),
                    url=url,
                    media=_clean(row.get("mediaName") or "东方财富")[:48],
                )
            )
    return [row for row in rows if row["title"] and "�" not in row["title"]]


def fetch(provider: str, symbol: str, day: date) -> dict[str, str]:
    check_scope(symbol, day, datetime.now(UTC))
    stamp = str(time_ns() // 1_000_000)
    raw = _get(provider, symbol, day, stamp)
    if provider.endswith("_news"):
        items: list[Any] = parse_news(raw, provider, symbol, stamp)
    else:
        items = parse_bars(raw, provider, symbol, day)
    return {"observations": json.dumps(items, ensure_ascii=False, separators=(",", ":"))}
