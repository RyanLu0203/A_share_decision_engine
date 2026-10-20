"""Closed, source-preserving cash implementation evidence, without P3 promotion."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any

import httpx

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.cninfo import (
    SHANGHAI,
    _issuer,
    _query_rows,
    _read,
    document_url,
    query_request,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

PROFILE = "cninfo.000001-cash-implementation-evidence.v1"
PARSER = "pypdf-6.19.0-complete-cash-notice-layout.v1"
UNIT_RULE = "cninfo.gross-cny-per-ten-existing-shares.v1"
POPULATION_START = date(2025, 1, 1)
POPULATION_END = date(2026, 10, 17)


@dataclass(frozen=True)
class NoticeProfile:
    title: str
    published: date
    document_sha256: str
    pages_sha256: str
    byte_size: int
    pages: int
    issuer_direct: bool


NOTICES = {
    "1223765073": NoticeProfile("2024年年度权益分派实施公告", date(2025, 6, 5),
        "8bf97bef99283c2095f82cb20f55487c7bd1830de471d6f5446ecd2cc6b4bc29",
        "9c859805770a59f05fac03152e15e7deccf1c21585a24477ba4a001060ab011b", 494878, 2, False),
    "1224693497": NoticeProfile("2025年半年度权益分派实施公告", date(2025, 9, 30),
        "97e7ef8fcfa0be1acf203c0409242cff48fbe0d8b58dbbb9c4adfe0ae15a82de",
        "f22dba5272ade2fc33f2bff69844ceaf6f80346b9572eb174930751ef2beb2d9", 145706, 3, True),
    "1225352449": NoticeProfile("2025年年度权益分派实施公告", date(2026, 6, 5),
        "8e9d5facebfd8c46e049f0e6b0839e2be31ef292a5e3db903591fc08be9af5b8",
        "7e049b144002f2b738aef4683c27dbfe5518ad8d45a9d483a1abeefef6e2318e", 139278, 2, False),
    "1225568476": NoticeProfile("2026年半年度权益分派实施公告", date(2026, 9, 17),
        "cf4f9d00ef78fcdc70d69a124709973e78913fc477d87094afb8c0cac3b33457",
        "6f0e5edfa7c230b6135c88ee8978f0109965e9c7ae17455046c24ffd667f0c64", 153289, 3, True),
}


def _clock(value: Any) -> datetime:
    if type(value) is not str:
        raise ValueError("cash-action source clock must be explicit")
    result = datetime.fromisoformat(value)
    if result.utcoffset() != timedelta(0) or result > datetime.now(UTC):
        raise ValueError("cash-action clock must be observed UTC")
    return result


def population_records(components: Any) -> tuple[dict[str, Any], ...]:
    """Replay all 22 bounded official intervals, including zero-result ones."""
    if type(components) is not list or len(components) != 2:
        raise ValueError("complete two-component metadata population required")
    intervals: list[tuple[date, date]] = []
    records: list[dict[str, Any]] = []
    for component in components:
        if (component["symbol"] != "000001.SZ"
            or component["identity_request"] != {"keyWord": "000001", "maxNum": "10"}
            or not _clock(component["capture_started_at"]) <= _clock(component["capture_completed_at"])):
            raise ValueError("cash-action population identity/clocks differ")
        issuer = _issuer(component["identity_response"], "000001.SZ")
        used: set[int] = set()
        component_count = 0
        component_intervals = []
        for interval in component["accepted_intervals"]:
            index = interval["attempt_index"]
            if type(index) is not int or index in used or not 0 <= index < len(component["query_attempts"]):
                raise ValueError("cash-action metadata query lineage differs")
            used.add(index)
            attempt = component["query_attempts"][index]
            start, end = date.fromisoformat(interval["start"]), date.fromisoformat(interval["end"])
            if (attempt["start"] != str(start) or attempt["end"] != str(end)
                or attempt["request"] != query_request("000001.SZ", start, end, issuer)
                or not _clock(component["capture_started_at"]) <= _clock(attempt["capture_started_at"])
                <= _clock(attempt["capture_completed_at"]) <= _clock(component["capture_completed_at"])):
                raise ValueError("cash-action metadata request/clocks differ")
            response = attempt["response"]
            if type(response.get("totalAnnouncement")) is int and response["totalAnnouncement"] == 0:
                if response.get("hasMore") is not False or response.get("announcements") not in ([], None):
                    raise ValueError("invalid zero-result disclosure query")
                accepted = []
            else:
                accepted = _query_rows(response, "000001.SZ", start, end)
            if type(interval["count"]) is not int or interval["count"] != len(accepted):
                raise ValueError("cash-action metadata source count differs")
            component_count += len(accepted)
            component_intervals.append((start, end))
            records.extend(accepted)
        if (used != set(range(len(component["query_attempts"])))
            or type(component["native_metadata_count"]) is not int
            or component_count != component["native_metadata_count"]
            or not component_intervals):
            raise ValueError("cash-action metadata component is incomplete")
        ordered = sorted(component_intervals)
        if str(ordered[0][0]) != component["start"] or str(ordered[-1][1]) != component["end"]:
            raise ValueError("cash-action component range differs")
        intervals.extend(ordered)
    expected = POPULATION_START
    for start, end in sorted(intervals):
        if start != expected:
            raise ValueError("cash-action metadata intervals have gaps or overlap")
        expected = end + timedelta(days=1)
    if (expected != POPULATION_END + timedelta(days=1) or len(intervals) != 22
        or len(records) != 153 or len({row["announcementId"] for row in records}) != 153):
        raise ValueError("cash-action metadata population differs from reviewed scope")
    by_id = {row["announcementId"]: row for row in records}
    for identifier, profile in NOTICES.items():
        row = by_id.get(identifier)
        if (row is None or row["announcementTitle"] != profile.title
            or row["adjunctUrl"] != f"finalpage/{profile.published}/{identifier}.PDF"
            or datetime.fromtimestamp(row["announcementTime"] / 1000, SHANGHAI).date() != profile.published):
            raise ValueError("reviewed implementation notice is missing or revised")
    return tuple(records)


def _one(pattern: str, text: str) -> tuple[str, ...]:
    matches = list(re.finditer(pattern, text))
    if len(matches) != 1:
        raise ValueError("cash-action source field is missing or ambiguous")
    return matches[0].groups()


def notice_terms(pages: Any, profile: NoticeProfile) -> dict[str, Any]:
    if (type(pages) is not list or len(pages) != profile.pages
        or any(type(page) is not str for page in pages) or sum(map(len, pages)) > 60_000
        or hashlib.sha256(canonical_bytes(pages)).hexdigest() != profile.pages_sha256):
        raise ValueError("complete cash-action text differs from reviewed PDF/parser binding")
    text = re.sub(r"\s+", "", "".join(pages))
    if (not text.startswith("证券代码：000001") or profile.title not in text  # noqa: RUF001 — exact native document punctuation
        or "不送红股，不以公积金转增股本" not in text or "差别化税率" not in text  # noqa: RUF001 — exact native document punctuation
        or re.search(r"本次(?:实施的分配方案与(?:股东大会|股东会|董事会)|权益分配方案内容与公司第[一二三四五六七八九十]+届董事会第[一二三四五六七八九十]+次会议)审议通过的分配方案一致", text) is None):
        raise ValueError("cash-action security, share or tax semantics unsupported")
    current, = _one(r"二、本次实施的权益分派方案(.*?)三、股权登记日与除权除息日", text)
    amount, = _one(r"向全体股东每10股派([0-9]+\.[0-9]+)元人民币现金（含税；", current)  # noqa: RUF001 — exact native document punctuation
    shares, = _one(r"(?:公司现有总股本|公司以总股本)([1-9][0-9,]*)股为基数", current)
    if not re.fullmatch(r"(?:[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)", shares):
        raise ValueError("cash-action share-count representation differs")
    dates = _one(r"股权登记日为：(\d{4})年(\d{1,2})月(\d{1,2})日，除权除息日为：(\d{4})年(\d{1,2})月(\d{1,2})日", text)  # noqa: RUF001 — exact native document punctuation
    record = date(*map(int, dates[:3]))
    ex_date = date(*map(int, dates[3:]))
    method, = _one(r"五、权益分派方法(.*?)六、", text)
    clearing = date(*map(int, _one(r"A股股东现金红利将于(\d{4})年(\d{1,2})月(\d{1,2})日", method)))
    direct = "以下A股股东的现金红利由本公司自行派发" in method
    payees: tuple[str, ...] = ()
    if direct:
        payee, = _one(r"股东名称1[0-9*]+(.*?)在权益分派业务申请期间", method)
        if not re.fullmatch(r"[A-Za-z\u4e00-\u9fff（）－()]{1,256}", payee):  # noqa: RUF001 — exact native document punctuation
            raise ValueError("issuer-direct payee evidence is incomplete")
        payees = (payee,)
    if direct is not profile.issuer_direct or not profile.published <= record <= ex_date <= clearing:
        raise ValueError("cash-action payment-channel or date semantics differ")
    with localcontext() as context:
        context.prec = 38
        gross = Decimal(amount) / Decimal(10)
        if gross <= 0:
            raise ValueError("cash dividend must be positive")
        gross_text = format(gross, "f")
    return {"cash_per_ten_source_cny": amount, "gross_cash_per_existing_share_cny": gross_text,
        "source_current_total_shares": shares.replace(",", ""), "bonus_shares_per_existing_share": "0",
        "capitalization_per_existing_share": "0", "record_date": str(record), "ex_date": str(ex_date),
        "clearing_cash_payment_date": str(clearing), "issuer_direct_payees": payees,
        "issuer_direct_cash_payment_date": None,
        "issuer_direct_date_basis": "NOT_STATED" if direct else "NOT_APPLICABLE",
        "uniform_cash_payment_date_attested": not direct, "tax_treatment": "HOLDER_DEPENDENT_NOT_COMPUTED",
        "source_lifecycle_status": "IMPLEMENTATION_ANNOUNCED"}


def project(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    if payload.get("profile") != PROFILE or payload.get("parser") != PARSER or payload.get("unit_rule") != UNIT_RULE:
        raise ValueError("cash-action source profile differs")
    records = population_records(payload["population"])
    metadata = {row["announcementId"]: row for row in records}
    observed = _clock(payload["observed_at"])
    metadata_end = max(_clock(c["capture_completed_at"]) for c in payload["population"])
    documents = payload["documents"]
    if type(documents) is not list or len(documents) != len(NOTICES):
        raise ValueError("complete four-notice source cohort required")
    seen, rows = set(), []
    for document in documents:
        identifier = document["source_announcement_id"]
        profile = NOTICES.get(identifier)
        if profile is None or identifier in seen:
            raise ValueError("unreviewed or duplicate implementation notice")
        seen.add(identifier)
        if (document["source_url"] != document_url(metadata[identifier])
            or document["document_sha256"] != profile.document_sha256
            or type(document["byte_size"]) is not int or document["byte_size"] != profile.byte_size
            or not metadata_end <= _clock(document["download_started_at"])
            <= _clock(document["download_completed_at"]) <= observed):
            raise ValueError("cash-action document identity/byte/clock evidence differs")
        rows.append({"symbol": "000001.SZ", "source_notice_id": identifier,
            "source_title": profile.title, "publication_date": str(profile.published),
            "source_url": document["source_url"], "document_sha256": profile.document_sha256,
            **notice_terms(document["page_texts"], profile)})
    return tuple(sorted(rows, key=lambda row: row["publication_date"]))


def source_result(payload: dict[str, Any]) -> ProviderResult:
    rows = project(payload)
    run = "cninfo-cash-" + hashlib.sha256(canonical_bytes(payload)).hexdigest()
    request = DataRequest(dataset=DatasetName.CORPORATE_ACTION, request_id=run, symbols=("000001.SZ",),
        start_date=POPULATION_START, end_date=POPULATION_END, options=payload)
    return ProviderResult(provider="cninfo", dataset=DatasetName.CORPORATE_ACTION, request=request,
        request_id=run, request_fingerprint=request_fingerprint(request), observed_at=_clock(payload["observed_at"]),
        source_columns=tuple(sorted(rows[0])), source_schema_version="cninfo.cash-implementation.source.v1",
        source_header_evidence=SourceHeaderEvidence.OBSERVED, rows=rows,
        warnings=("NATIVE_SOURCE_EVIDENCE_ONLY", "ACTION_REVISION_POPULATION_NOT_ATTESTED",
                  "PAYMENT_CHANNEL_QUALIFIED_SCHEDULE_REQUIRED", "NO_CANONICAL_CORPORATE_ACTION_PUBLICATION"))


def document_pages(body: bytes) -> list[str]:
    if not body.startswith(b"%PDF-") or len(body) > 1_048_576:
        raise ValueError("cash-action PDF exceeds the reviewed byte budget")
    try:
        result = subprocess.run([sys.executable, "-I", "-m", "ashare_decision_engine.data.cash_action_pdf_worker"],
            input=body, capture_output=True, timeout=12, check=False)
        if result.returncode != 0 or len(result.stdout) > 250_000:
            raise ValueError("cash-action PDF parser failed or exceeded budget")
        value = json.loads(result.stdout)
        if (type(value) is not list or not 1 <= len(value) <= 8
            or any(type(page) is not str for page in value) or sum(map(len, value)) > 60_000):
            raise ValueError("cash-action PDF parser shape differs")
        return value
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError("cash-action PDF parser unavailable or timed out") from None


def capture(population: list[dict[str, Any]], *, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    metadata = {row["announcementId"]: row for row in population_records(population)}
    documents = []
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False, transport=transport) as client:
        for identifier, profile in NOTICES.items():
            began = datetime.now(UTC)
            url = document_url(metadata[identifier])
            with client.stream("GET", url) as response:
                body = _read(response, limit=1_048_576)
            if len(body) != profile.byte_size or hashlib.sha256(body).hexdigest() != profile.document_sha256:
                raise ValueError("cash-action PDF changed; a new reviewed profile is required")
            pages = document_pages(body)
            notice_terms(pages, profile)
            documents.append({"source_announcement_id": identifier, "source_url": url,
                "document_sha256": profile.document_sha256, "byte_size": len(body), "page_texts": pages,
                "download_started_at": began.isoformat(), "download_completed_at": datetime.now(UTC).isoformat()})
    payload = {"profile": PROFILE, "parser": PARSER, "unit_rule": UNIT_RULE,
               "population": population, "documents": documents, "observed_at": datetime.now(UTC).isoformat()}
    project(payload)
    return payload
