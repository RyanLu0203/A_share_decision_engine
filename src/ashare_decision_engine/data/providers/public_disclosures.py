"""Seven calendar days of CNINFO announcement references for one SH/SZ issuer.

This research index does not fetch attachments, prove their contents or certify
historical completeness. Publication dates are conservative Shanghai calendar days.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from operator import itemgetter
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.quote_review import check_scope

if TYPE_CHECKING:
    import httpx

ENDPOINTS = {"cninfo": "https://www.cninfo.com.cn/new/hisAnnouncement/query"}
ANNUAL_CATEGORY = "category_ndbg_szsh"
IDENTITY_URL = "https://www.cninfo.com.cn/new/information/topSearch/query"
_FILES = "https://static.cninfo.com.cn/"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PAGE = 30
_WINDOW = timedelta(days=6)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate CNINFO field")
    return row


def _post(client: httpx.Client, url: str, form: dict[str, str], limit: int) -> object:
    body = bytearray()
    with client.stream("POST", url, data=form) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=16384):
            body.extend(chunk)
            if len(body) > limit:
                raise ValueError("CNINFO response exceeds budget")
    return json.loads(body, object_pairs_hook=_unique)


def _issuer(client: httpx.Client, code: str) -> str:
    result = _post(client, IDENTITY_URL, {"keyWord": code, "maxNum": "10"}, 131072)
    if not isinstance(result, list) or not 1 <= len(result) <= 10:
        raise ValueError("invalid CNINFO lookup")
    matches = []
    for row in result:
        if not isinstance(row, dict):
            raise ValueError("invalid CNINFO identity")
        if row.get("code") == code and row.get("category") == "A股":
            matches.append(row.get("orgId"))
    # Treat the identifier as opaque. Dual listings can use a Hong Kong orgId.
    if (
        len(matches) != 1
        or not isinstance(matches[0], str)
        or not re.fullmatch(r"[A-Za-z0-9]{1,32}", matches[0])
    ):
        raise ValueError("missing or ambiguous CNINFO issuer")
    return matches[0]


def _index(payload: object, code: str, issuer: str) -> list[dict[str, str]]:
    if not isinstance(payload, dict) or payload.get("hasMore") is not False:
        raise ValueError("incomplete CNINFO page")
    total, rows = payload.get("totalAnnouncement"), payload.get("announcements")
    count = payload.get("totalRecordNum", total)
    if (
        type(total) is not int
        or type(count) is not int
        or count != total
        or not 0 <= total <= _PAGE
        or "announcements" not in payload
    ):
        raise ValueError("invalid CNINFO announcement count")
    if total == 0 and rows is None:
        return []
    if not isinstance(rows, list) or len(rows) != total:
        raise ValueError("CNINFO announcement count mismatch")
    records = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.get("secCode") != code
            or row.get("orgId") != issuer
            or row.get("adjunctType") != "PDF"
            or not isinstance(row.get("adjunctUrl"), str)
        ):
            raise ValueError("unexpected CNINFO security, issuer or document")
        stamp = row.get("announcementTime")
        if type(stamp) is not int or not 0 <= stamp < 10**13:
            raise ValueError("invalid CNINFO observation time")
        published = datetime.fromtimestamp(stamp // 1000, _SHANGHAI).date()
        records.append(
            {
                "day": published.isoformat(),
                "id": row.get("announcementId"),
                "title": row.get("announcementTitle"),
                "url": _FILES + row["adjunctUrl"],
            }
        )
    return records


def validate_disclosure_rows(records: object, day: date) -> list[dict[str, str]]:
    """Recheck already parsed CNINFO rows, including the seven-day window and URL binding."""
    if type(day) is not date or day < date.min + _WINDOW:
        raise ValueError("invalid CNINFO review date")
    if not isinstance(records, list) or len(records) > _PAGE:
        raise ValueError("invalid CNINFO index")
    seen: set[str] = set()
    for row in records:
        if (
            not isinstance(row, dict)
            or set(row) != {"day", "id", "title", "url"}
            or not all(isinstance(v, str) for v in row.values())
        ):
            raise ValueError("invalid CNINFO fields")
        identifier, title = row["id"], row["title"]
        if not re.fullmatch(r"[0-9]{6,20}", identifier) or identifier in seen:
            raise ValueError("invalid or duplicate CNINFO id")
        seen.add(identifier)
        published = date.fromisoformat(row["day"])
        if row["day"] != published.isoformat() or not day - _WINDOW <= published <= day:
            raise ValueError("CNINFO publication outside seven-day window")
        if row["url"] != f"{_FILES}finalpage/{published}/{identifier}.PDF":
            raise ValueError("invalid CNINFO attachment reference")
        if (
            not title.strip()
            or len(title) > 512
            or not title.replace("\u3000", " ").isprintable()
            or re.search(r"[<>\[\]`|\\]|://|javascript:|data:", title, re.IGNORECASE)
        ):
            raise ValueError("unsafe CNINFO title")
    return sorted(records, key=itemgetter("day", "id"))


def _canonical(records: list[dict[str, str]]) -> str:
    return json.dumps(records, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def validate_disclosures(values: dict[str, str], day: date) -> list[dict[str, str]]:
    """Recheck a compact index offline, without inferring issuer or PDF provenance."""
    if not isinstance(values, dict) or set(values) != {"disclosures"}:
        raise ValueError("expected one CNINFO index")
    text = values["disclosures"]
    if not isinstance(text, str) or len(text) > 65536:
        raise ValueError("invalid CNINFO index size")
    records = validate_disclosure_rows(json.loads(text, object_pairs_hook=_unique), day)
    if text != _canonical(records):
        raise ValueError("noncanonical CNINFO index")
    return records


def fetch_disclosures(symbol: str, trade_date: date) -> dict[str, str]:
    """Complete seven-day index for news and headline screening."""
    return _disclosures(symbol, trade_date, annual=False)


def fetch_annual_index(symbol: str, day: date) -> dict[str, str]:
    """One filing date and annual category. Never use this subset for risk screening."""
    return _disclosures(symbol, day, annual=True)


def _disclosures(symbol: str, trade_date: date, *, annual: bool) -> dict[str, str]:
    import httpx

    began = datetime.now(_SHANGHAI)
    if (
        not isinstance(symbol, str)
        or type(trade_date) is not date
        or trade_date < date.min + _WINDOW
    ):
        raise ValueError("invalid CNINFO request")
    check_scope(symbol, trade_date, began)
    code = symbol[:6]
    with httpx.Client(
        timeout=6,
        follow_redirects=False,
        trust_env=False,
        headers={"Referer": "https://www.cninfo.com.cn/", "User-Agent": "Mozilla/5.0"},
    ) as client:
        issuer = _issuer(client, code)
        form = {
            "pageNum": "1",
            "pageSize": str(_PAGE),
            "column": "sse" if symbol.endswith(".SH") else "szse",
            "tabName": "fulltext",
            "stock": f"{code},{issuer}",
            "seDate": f"{trade_date if annual else trade_date - _WINDOW}~{trade_date}",
            "searchkey": "",
            "secid": "",
            "category": ANNUAL_CATEGORY if annual else "",
            "trade": "",
            "sortName": "",
            "sortType": "",
            "isHLtitle": "false",
        }
        payload = _post(client, ENDPOINTS["cninfo"], form, 1048576)
    rows = validate_disclosure_rows(_index(payload, code, issuer), trade_date)
    if annual and any(r["day"] != trade_date.isoformat() for r in rows):
        raise ValueError("annual index returned a different filing date")
    # A date-only record is incomplete until that Shanghai calendar day ends.
    complete = [row for row in rows if row["day"] < began.date().isoformat()]
    return {"disclosures": _canonical(complete)}
