"""Public SZSE calendar and suspension-event observations, never daily-state attestations.

Endpoints follow the exchange's own calendar JavaScript and memo page. No CSMAR
credential, environment proxy, redirect, retry or weekday-derived session is used.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as civil_time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ashare_decision_engine.data.providers.csmar import _object

MONTH_URL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
MEMO_URL = "https://www.szse.cn/api/report/ShowReport/data"
CALENDAR_PAGE = "https://www.szse.cn/aboutus/calendar/"
MEMO_PAGE = "https://www.szse.cn/disclosure/memo/index.html"
MAX_EVENT_ROWS = 100


def supported_scope(symbol: str, start: date, end: date) -> None:
    if not re.fullmatch(r"(?:00\d{4}|30\d{4})\.SZ", symbol):
        raise ValueError("coverage v1 supports one SZSE A-share symbol only")
    if not 0 <= (end-start).days <= 30 or (start.year, start.month) != (end.year, end.month):
        raise ValueError("coverage v1 requires one month and at most 31 civil dates")
    if start.year < 2005 or end >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("coverage v1 requires past dates since 2005")


def _decode(raw: bytes) -> Any:
    if not 0 < len(raw) <= 1_048_576:
        raise ValueError("SZSE source exceeds byte budget")
    return json.loads(raw, object_pairs_hook=_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite source")))


def parse_month(raw: bytes, month: str) -> dict[date, bool]:
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("invalid calendar month")
    year, number = map(int, month.split("-"))
    expected = {date(year, number, day) for day in range(1, calendar.monthrange(year, number)[1]+1)}
    source = _decode(raw)
    rows = source.get("data") if isinstance(source, dict) else None
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError("calendar must cover every natural day exactly once")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or type(row.get("jybz")) is not str or row["jybz"] not in {"0", "1"}:
            raise ValueError("unrecognized calendar state")
        day = date.fromisoformat(row["jyrq"])
        if day not in expected or day in result:
            raise ValueError("duplicate or out-of-month calendar day")
        result[day] = row["jybz"] == "1"
    return result


def memo_request(symbol: str, page: int) -> dict[str, str]:
    if not re.fullmatch(r"(?:00\d{4}|30\d{4})\.SZ", symbol) or type(page) is not int or not 1 <= page <= 10:
        raise ValueError("invalid bounded suspension request")
    # No start filter: interval-only queries would omit carry-in suspensions.
    return {"SHOWTYPE": "JSON", "CATALOGID": "1798", "txtDmorjc": symbol[:6], "PAGENO": str(page)}


def parse_memo(raw: bytes, symbol: str, page: int) -> tuple[int, int, list[dict[str, Any]]]:
    memo_request(symbol, page)
    tables = _decode(raw)
    if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict):
        raise ValueError("ambiguous suspension table")
    metadata, rows = tables[0].get("metadata"), tables[0].get("data")
    if not isinstance(metadata, dict) or not isinstance(rows, list):
        raise ValueError("invalid suspension metadata")
    if metadata.get("catalogid") != "1798" or metadata.get("tabkey") != "tab1" or metadata.get("name") != "停复牌提示":
        raise ValueError("unexpected suspension projection")
    columns = {"zqdm": "证券代码", "zqjc": "证券简称", "tpkssj": "停牌时间",
               "fpkssj": "复牌时间", "tpsj": "停牌期限", "tpyy": "停牌原因"}
    if metadata.get("cols") != columns:
        raise ValueError("suspension schema changed")
    conditions = metadata.get("conditions")
    if not isinstance(conditions, list) or not all(isinstance(item, dict) for item in conditions):
        raise ValueError("missing query-scope echo")
    scope = {item.get("name"): item.get("defaultValue") for item in conditions}
    if len(scope) != len(conditions) or scope.get("txtDmorjc") != symbol[:6] or scope.get("txtKsrq") != "" or scope.get("txtZzrq") != "":
        raise ValueError("suspension source has wrong symbol or a date filter")
    total, pages = metadata.get("recordcount"), metadata.get("pagecount")
    if type(total) is not int or type(pages) is not int:
        raise ValueError("invalid pagination metadata")
    for value in (metadata.get("pagesize"), metadata.get("pageno")):
        if type(value) is not int:
            raise ValueError("invalid pagination metadata")
    if not 0 <= total <= MAX_EVENT_ROWS or metadata["pagesize"] != 10 or metadata["pageno"] != page:
        raise ValueError("pagination exceeds bounded projection")
    if pages != (total+9)//10 or page > max(1, pages) or len(rows) != min(10, max(0, total-(page-1)*10)):
        raise ValueError("partial or inconsistent suspension page")
    projected: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(columns) or row["zqdm"] != symbol[:6]:
            raise ValueError("unexpected suspension row scope")
        if any(not isinstance(value, str) or len(value) > 1024 for value in row.values()):
            raise ValueError("invalid suspension text")
        start_text, resume_text, duration = (row[k].strip() for k in ("tpkssj", "fpkssj", "tpsj"))
        start_match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) 开市", start_text)
        resume_match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) 开市", resume_text)
        start_day = date.fromisoformat(start_match[1]) if start_match else None
        resume_day = date.fromisoformat(resume_match[1]) if resume_match else None
        kind = "UNRESOLVED"
        if not start_text and resume_day and duration in {"今起复牌", "取消停牌"}:
            kind = "RESUMPTION"
        elif duration == "1天" and start_day and resume_day and start_day < resume_day:
            kind = "DECLARED_FULL_DAY_INTERVAL"
        projected.append({"symbol": symbol, "start_date": start_day,
                          "resume_date": resume_day, "event_kind": kind,
                          "source_row_sha256": hashlib.sha256(json.dumps(row, ensure_ascii=False,
                              sort_keys=True, separators=(",", ":")).encode()).hexdigest()})
    return total, pages, projected


def replay_sources(raws: list[bytes], symbol: str, month: str) -> tuple[dict[date, bool], list[dict[str, Any]]]:
    if not 2 <= len(raws) <= 11:
        raise ValueError("coverage requires calendar and complete bounded memo pages")
    sessions = parse_month(raws[0], month)
    total, pages, _ = parse_memo(raws[1], symbol, 1)
    if len(raws) != 1+max(1, pages):
        raise ValueError("missing or extra suspension pages")
    events = []
    for page, raw in enumerate(raws[1:], start=1):
        observed_total, observed_pages, projected = parse_memo(raw, symbol, page)
        if (observed_total, observed_pages) != (total, pages):
            raise ValueError("source changed during pagination")
        # Preserve duplicate published entries. The audit marks uniqueness FAIL;
        # capture must retain the exact evidence rather than silently deduplicate it.
        events.extend(projected)
    if len(events) != total:
        raise ValueError("event count differs from source total")
    return sessions, events


@dataclass(frozen=True)
class MemoSampleEvent:
    kind: str
    start: date | None
    resume: date | None
    source_row_sha256: str


def sample_events(raws: list[bytes], symbol: str, month: str) -> list[MemoSampleEvent]:
    """Additional observation-only semantics; v1 event normalization is unchanged."""
    replay_sources(raws, symbol, month)
    result = []
    for raw in raws[1:]:
        for row in _decode(raw)[0]["data"]:
            start, resume, duration = (row[key].strip() for key in ("tpkssj", "fpkssj", "tpsj"))
            begin = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) 开市", start)
            end = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) 开市", resume)
            intraday = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})", resume)
            begin_day = date.fromisoformat(begin[1]) if begin else None
            end_day = date.fromisoformat(end[1]) if end else None
            kind = "UNRESOLVED"
            if begin_day and end_day and begin_day < end_day and duration == "1天":
                kind = "ONE_DAY_INTERVAL"
            elif begin_day and not resume and duration in {"特停", "停牌"}:
                kind = "OPENING_SUSPENSION_NOTICE"
            elif not start and end_day and duration == "今起复牌":
                kind = "OPENING_RESUMPTION_NOTICE"
            elif begin_day and intraday and duration == "1小时":
                clock = civil_time.fromisoformat(intraday[2])
                if date.fromisoformat(intraday[1]) == begin_day and clock == civil_time(10, 30):
                    kind, end_day = "DECLARED_ONE_HOUR_INTRADAY", begin_day
            digest = hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            result.append(MemoSampleEvent(kind, begin_day, end_day, digest))
    return result


class SzseCoverageClient:
    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def _get(self, url: str, params: dict[str, str]) -> bytes:
        started = time.monotonic()
        try:
            with (httpx.Client(timeout=15, follow_redirects=False, trust_env=False,
                              transport=self._transport) as client,
                  client.stream("GET", url, params=params) as response):
                if response.status_code != 200:
                    raise ValueError("SZSE source unavailable")
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > 1_048_576 or time.monotonic()-started > 30:
                        raise ValueError("SZSE source exceeds budget")
                return bytes(raw)
        except httpx.HTTPError:
            raise ValueError("SZSE transport failed; details withheld") from None

    def capture(self, symbol: str, start: date, end: date) -> list[bytes]:
        supported_scope(symbol, start, end)
        month = start.strftime("%Y-%m")
        started = time.monotonic()
        raws = [self._get(MONTH_URL, {"month": month})]
        parse_month(raws[0], month)
        raws.append(self._get(MEMO_URL, memo_request(symbol, 1)))
        _, pages, _ = parse_memo(raws[1], symbol, 1)
        for page in range(2, pages+1):
            if time.monotonic()-started > 60:
                raise ValueError("coverage capture exceeds total time budget")
            raws.append(self._get(MEMO_URL, memo_request(symbol, page)))
        if time.monotonic()-started > 60:
            raise ValueError("coverage capture exceeds total time budget")
        replay_sources(raws, symbol, month)
        return raws


def source_hashes(raws: list[bytes]) -> tuple[str, ...]:
    return tuple(hashlib.sha256(raw).hexdigest() for raw in raws)
