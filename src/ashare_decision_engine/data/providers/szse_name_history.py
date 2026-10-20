"""Offline replay of SZSE's complete, one-page short-name change projection."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.providers.szse_directory import DirectoryCapture
from ashare_decision_engine.data.security_names import (
    SecurityNameHistoryObservation,
    SecurityNameIntervalObservation,
)

NORMALIZER_VERSION = "szse.short-name-history-observation.v1"
_URL = "https://www.szse.cn/api/report/ShowReport/data"
_COLUMNS = {
    "bghzqjc": "变更后简称",
    "bgqzqjc": "变更前简称",
    "bgrq": "变更日期",
    "zqdm": "证券代码",
    "zqjc": "证券简称",
}
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def replay_short_name_history(
    capture: DirectoryCapture,
    *,
    symbol: str,
    listing_anchor_date: date,
    decision_time: datetime,
) -> SecurityNameHistoryObservation:
    """Preserve dated name changes without inferring listing or risk history.

    The listing date is a separately qualified caller anchor, not a fact proved
    by this name endpoint. Zero events cannot establish an initial name. Larger
    multi-page populations require a future replay profile rather than truncation.
    """
    if re.fullmatch(r"[0-9]{6}\.SZ", symbol) is None or type(listing_anchor_date) is not date:
        raise ValueError("short-name replay requires an exact SZSE symbol and listing date")
    params = {
        "CATALOGID": "SSGSGMXX",
        "PAGENO": "1",
        "SHOWTYPE": "JSON",
        "TABKEY": "tab2",
        "txtZqdm": symbol[:6],
    }
    if (
        capture.url != _URL
        or len(capture.parameters) != len(params)
        or dict(capture.parameters) != params
        or type(capture.status_code) is not int
        or capture.status_code != 200
        or type(capture.body) is not bytes
        or not 0 < len(capture.body) <= 1_048_576
    ):
        raise ValueError("short-name source request/status/byte budget differs")
    began, completed, cutoff = (
        _aware(t) for t in (capture.started_at, capture.completed_at, decision_time)
    )
    if not began <= completed <= cutoff:
        raise ValueError("short-name source clocks are reversed or unavailable")
    day = completed.astimezone(_SHANGHAI).date()
    if began.astimezone(_SHANGHAI).date() != day:
        raise ValueError("short-name capture spans different source dates")
    tables = json.loads(capture.body, object_pairs_hook=_object, parse_constant=_nonfinite)
    if (
        type(tables) is not list
        or len(tables) != 2
        or any(type(t) is not dict or type(t.get("metadata")) is not dict for t in tables)
        or [t["metadata"].get("tabkey") for t in tables] != ["tab1", "tab2"]
    ):
        raise ValueError("short-name table projection differs")
    table = tables[1]
    metadata, rows = table["metadata"], table.get("data")
    if table.get("error") is not None or type(rows) is not list:
        raise ValueError("short-name source table failed")
    if (
        metadata.get("catalogid"),
        metadata.get("name"),
        metadata.get("cols"),
        metadata.get("subname"),
    ) != ("SSGSGMXX", "简称变更", _COLUMNS, day.isoformat()) or any(
        metadata.get(k) not in (None, "") for k in ("notes", "header", "footer")
    ):
        raise ValueError("short-name source identity/date/notes differ")
    if (
        any(
            type(metadata.get(k)) is not int
            for k in ("recordcount", "pagecount", "pagesize", "pageno")
        )
        or not 1 <= metadata["recordcount"] <= 20
        or (metadata["pagecount"], metadata["pagesize"], metadata["pageno"]) != (1, 20, 1)
        or len(rows) != metadata["recordcount"]
    ):
        raise ValueError("short-name history is empty or not completely paged")
    conditions = metadata.get("conditions")
    if (
        type(conditions) is not list
        or len(conditions) != 3
        or any(type(c) is not dict for c in conditions)
    ):
        raise ValueError("short-name query-scope echo differs")
    scope = {c.get("name"): c.get("defaultValue") for c in conditions}
    if len(scope) != len(conditions) or scope != {
        "txtZqdm": symbol[:6],
        "txtKsrq": "",
        "txtZzrq": "",
    }:
        raise ValueError("short-name population has a wrong symbol or date filter")
    events: list[tuple[date, str, str, str]] = []
    for row in rows:
        if type(row) is not dict or set(row) != set(_COLUMNS) or row["zqdm"] != symbol[:6]:
            raise ValueError("short-name row projection/symbol differs")
        if any(
            type(v) is not str
            or not v.strip()
            or v != v.strip()
            or len(v) > 128
            or "<" in v
            or ">" in v
            for v in row.values()
        ):
            raise ValueError("short-name row contains unqualified text")
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", row["bgrq"]) is None:
            raise ValueError("short-name change date differs")
        changed = date.fromisoformat(row["bgrq"])
        if not listing_anchor_date < changed <= day or row["bgqzqjc"] == row["bghzqjc"]:
            raise ValueError("short-name change lies outside the scope or does not change")
        events.append((changed, row["bgqzqjc"], row["bghzqjc"], row["zqjc"]))
    events.sort()
    if len({e[0] for e in events}) != len(events) or any(a[2] != b[1] for a, b in pairwise(events)):
        raise ValueError("short-name chain has duplicate dates or does not join")
    if any(e[3] != events[-1][2] for e in events):
        raise ValueError("short-name current labels disagree")
    intervals = []
    start, name = listing_anchor_date, events[0][1]
    for changed, _before, after, _current in events:
        intervals.append(
            SecurityNameIntervalObservation(name=name, effective_from=start, effective_to=changed)
        )
        start, name = changed, after
    intervals.append(
        SecurityNameIntervalObservation(name=name, effective_from=start, effective_to=None)
    )
    return SecurityNameHistoryObservation(
        symbol=symbol,
        provider="szse",
        normalizer_version=NORMALIZER_VERSION,
        source_sha256=hashlib.sha256(capture.body).hexdigest(),
        listing_anchor_date=listing_anchor_date,
        observed_through=day,
        available_at=completed,
        intervals=tuple(intervals),
    )


def _aware(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("short-name clocks must be timezone-aware")
    return value.astimezone(UTC)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate short-name JSON key")
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise ValueError("nonfinite short-name JSON value")
