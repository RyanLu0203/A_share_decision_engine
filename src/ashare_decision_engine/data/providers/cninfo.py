"""Bounded official SZSE issuer disclosures, cross-checked against CSMAR IDs."""

from __future__ import annotations

import hashlib
import json
import re
import time as elapsed
from collections.abc import Mapping
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ashare_decision_engine.data.announcements import (
    AnnouncementAuthority,
    AnnouncementCategory,
    AnnouncementDocumentMetadata,
    AnnouncementLanguage,
    AnnouncementPublicationTimeBasis,
)
from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.providers.csmar import CsmarError, _object

QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
IDENTITY_URL = "https://www.cninfo.com.cn/new/information/topSearch/query"
FILE_BASE = "https://static.cninfo.com.cn/"
SOURCE_PROFILE = "cninfo.csmar-id-crosschecked-metadata.v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _scope(symbol: str, start: date, end: date) -> None:
    if re.fullmatch(r"(?:00\d{4}|30\d{4})\.SZ", symbol) is None or not 0 <= (end-start).days <= 30:
        raise ValueError("CNINFO v1 requires one SZSE security and at most 31 dates")


def query_request(symbol: str, start: date, end: date, org_id: str) -> dict[str, str]:
    _scope(symbol, start, end)
    # The official lookup returns both legacy gssz IDs and ten-digit IDs.
    # Keep either value opaque; neither is derived from the security code.
    if re.fullmatch(r"(?:gssz[0-9]{7,20}|[0-9]{10})", org_id) is None:
        raise ValueError("official SZSE issuer identity is missing")
    return {"pageNum": "1", "pageSize": "30", "column": "szse", "tabName": "fulltext",
            "stock": f"{symbol[:6]},{org_id}", "seDate": f"{start}~{end}", "searchkey": "", "secid": "",
            "category": "", "trade": "", "sortName": "", "sortType": "", "isHLtitle": "false"}


def document_url(row: Mapping[str, Any]) -> str:
    identifier, relative = row.get("announcementId"), row.get("adjunctUrl")
    if (type(identifier) is not str or re.fullmatch(r"\d{6,20}", identifier) is None
        or type(relative) is not str
        or re.fullmatch(rf"finalpage/\d{{4}}-\d{{2}}-\d{{2}}/{identifier}\.PDF", relative) is None):
        raise ValueError("unaccepted official PDF reference")
    return FILE_BASE+relative


def capture(symbol: str, start: date, end: date, *, transport: httpx.BaseTransport | None = None) -> tuple[dict[str, Any], dict[str, bytes]]:
    _scope(symbol, start, end)
    began = datetime.now(UTC)
    documents: dict[str, bytes] = {}
    try:
        with httpx.Client(timeout=20, trust_env=False, follow_redirects=False, transport=transport) as client:
            identity_request = {"keyWord": symbol[:6], "maxNum": "10"}
            with client.stream("POST", IDENTITY_URL, data=identity_request,
                               headers={"Referer": "https://www.cninfo.com.cn/", "User-Agent": "Mozilla/5.0"}) as response:
                identity_rows = json.loads(_read(response, limit=131_072), object_pairs_hook=_object)
            request = query_request(symbol, start, end, _issuer(identity_rows, symbol))
            with client.stream("POST", QUERY_URL, data=request,
                               headers={"Referer": "https://www.cninfo.com.cn/", "User-Agent": "Mozilla/5.0"}) as response:
                raw = _read(response, limit=1_048_576)
            value = json.loads(raw, object_pairs_hook=_object)
            rows = _query_rows(value, symbol, start, end)
            for row in rows:
                with client.stream("GET", document_url(row)) as response:
                    documents[row["announcementId"]] = _read(response, limit=4_194_304)
            if sum(map(len, documents.values())) > 16_777_216:
                raise ValueError("CNINFO batch document budget exceeded")
    except (httpx.HTTPError, ValueError):
        raise CsmarError("official disclosure transport or schema rejected", code="OFFICIAL_DISCLOSURE_UNAVAILABLE") from None
    return {"profile": SOURCE_PROFILE, "request": request, "response": value,
            "identity_request": identity_request, "identity_response": identity_rows,
            "capture_started_at": began.isoformat(), "capture_completed_at": datetime.now(UTC).isoformat()}, documents


def _read(response: httpx.Response, *, limit: int) -> bytes:
    if response.status_code != 200:
        raise ValueError("official disclosure request rejected")
    began, data = elapsed.monotonic(), bytearray()
    for chunk in response.iter_bytes(65536):
        data.extend(chunk)
        if len(data) > limit or elapsed.monotonic()-began > 45:
            raise ValueError("official disclosure byte/time budget exceeded")
    if not data:
        raise ValueError("empty official disclosure response")
    return bytes(data)


def _issuer(rows: Any, symbol: str) -> str:
    if not isinstance(rows, list) or not 1 <= len(rows) <= 10 or any(not isinstance(row, dict) for row in rows):
        raise ValueError("official issuer lookup is invalid")
    matches = [row for row in rows if row.get("code") == symbol[:6] and row.get("category") == "A股"]
    if len(matches) != 1 or type(matches[0].get("orgId")) is not str:
        raise ValueError("official issuer lookup is ambiguous")
    return str(matches[0]["orgId"])


def _query_rows(value: Any, symbol: str, start: date, end: date) -> list[dict[str, Any]]:
    rows = value.get("announcements") if isinstance(value, dict) else None
    total = value.get("totalAnnouncement") if isinstance(value, dict) else None
    if (type(total) is not int or not 1 <= total <= 30 or not isinstance(rows, list)
        or len(rows) != total or value.get("hasMore") is not False):
        raise ValueError("official disclosure population exceeds single-page profile")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.get("secCode") != symbol[:6]
            or row.get("adjunctType") != "PDF" or type(row.get("announcementTime")) is not int
            or not isinstance(row.get("announcementTitle"), str)
            or any(char in row["announcementTitle"] for char in "<>")
            or row["announcementId"] in seen):
            raise ValueError("official disclosure identity/schema differs")
        observed_day = datetime.fromtimestamp(row["announcementTime"]/1000, SHANGHAI).date()
        if not start <= observed_day <= end:
            raise ValueError("official disclosure publication outside query dates")
        document_url(row)
        seen.add(row["announcementId"])
    return rows


def normalize(
    capture: dict[str, Any], documents: dict[str, bytes], csmar_rows: list[dict[str, Any]],
    *, symbol: str, start: date, end: date, run_id: str,
) -> tuple[AnnouncementDocumentMetadata, ...]:
    """Document hashes come only from retrieved PDF bytes, never metadata text."""
    if (capture.get("profile") != SOURCE_PROFILE
        or capture.get("identity_request") != {"keyWord": symbol[:6], "maxNum": "10"}
        or capture.get("request") != query_request(symbol, start, end, _issuer(capture.get("identity_response"), symbol))):
        raise ValueError("official disclosure request profile differs")
    began, observed = (datetime.fromisoformat(capture[key]) for key in ("capture_started_at", "capture_completed_at"))
    if (began.utcoffset() is None or observed.utcoffset() is None or not began <= observed <= datetime.now(UTC)):
        raise ValueError("official disclosure capture clocks invalid")
    rows = _query_rows(capture["response"], symbol, start, end)
    native = {str(row["AnnouncementID"]): row for row in csmar_rows}
    if len(native) != len(csmar_rows) or set(native) != {row["announcementId"] for row in rows} or set(documents) != set(native):
        raise ValueError("CSMAR and official announcement population/IDs disagree")
    records = []
    for row in rows:
        identifier = row["announcementId"]
        body = documents[identifier]
        if not body.startswith(b"%PDF-") or not 100 <= len(body) <= 4_194_304:
            raise ValueError("official document is not a bounded PDF")
        pub_day = datetime.fromtimestamp(row["announcementTime"]/1000, SHANGHAI).date()
        if (native[identifier]["Symbol"] != symbol[:6] or native[identifier]["DeclareDate"] != str(pub_day)
            or native[identifier]["Title"].split("：", 1)[-1] != row["announcementTitle"]):  # noqa: RUF001 — source title separator
            raise ValueError("CSMAR and official disclosure symbol/date/title differ")
        published = datetime.combine(pub_day, time.max, tzinfo=SHANGHAI)
        if published > observed:
            raise ValueError("date-only disclosure is not yet conservatively available")
        records.append(AnnouncementDocumentMetadata(
            document_id=f"cninfo:{identifier}", source_announcement_id=identifier,
            authority=AnnouncementAuthority.CNINFO, symbols=(symbol,), category=AnnouncementCategory.OTHER_OFFICIAL_DISCLOSURE,
            source_document_type_raw=row["adjunctType"], language=AnnouncementLanguage.SIMPLIFIED_CHINESE,
            title=row["announcementTitle"], source_document_reference=document_url(row),
            document_sha256=hashlib.sha256(body).hexdigest(), media_type="application/pdf", byte_size=len(body),
            published_at=published, publication_time_basis=AnnouncementPublicationTimeBasis.SOURCE_DATE_END_OF_DAY,
            pit=PITMetadata(event_time=published, available_at=observed, observed_at=observed, ingested_at=observed,
                            provider="cninfo", source_record_id=f"cninfo:{identifier}", ingestion_run_id=run_id),
        ))
    return tuple(sorted(records, key=lambda item: item.document_id))
