"""Pinned public financial-table evidence; no canonical fact or P3 promotion.

The two reviewed source documents and parser output hashes form a closed source
epoch. New/revised PDFs require a new reviewed profile. Full PDF bodies remain
in memory only; exact selected table pages and native metadata are replayable.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.cninfo import (
    _issuer,
    _query_rows,
    _read,
    document_url,
    query_request,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

PROFILE = "cninfo.000001-original-income-evidence.v1"
PARSER = "pypdf-6.19.0-layout-selected-two-pages.v1"
UNIT_DICTIONARY = "cninfo.consolidated-income-cny-million.v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class FilingProfile:
    title: str
    period_end: date
    publication_date: date
    first_page_index: int
    document_sha256: str
    page_text_sha256: str
    byte_size: int


FILINGS = {
    "1225022887": FilingProfile("2025年年度报告", date(2025, 12, 31), date(2026, 3, 21), 119,
        "2273565ecbe1b32536631fd4a019a4f4a990f4c793cfd5b70eae90d44d3ff16c",
        "2e058cfddbb8934e9b62b2db4fd7d1f419c6668769b93983b4516b9ceb54ee52", 1_975_076),
    "1225475344": FilingProfile("2026年半年度报告", date(2026, 6, 30), date(2026, 8, 15), 86,
        "04f7b69417f665164ea6b8c636bc6a1ec1f399cedc97faa0662226a54b4f5527",
        "179a5a38c0e1c6a0334742d603a322a3dd8df83d0132aeea71332e25bc321306", 1_472_390),
}
METRIC_LABELS = {
    "revenue_million_cny": "营业收入合计",
    "operating_profit_million_cny": "四、营业利润",
    "total_net_profit_million_cny": "六、净利润",
}
_NUMBER = r"\(?-?(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)\)?"


def _clock(value: Any) -> datetime:
    if type(value) is not str:
        raise ValueError("financial source clock must be explicit")
    clock = datetime.fromisoformat(value)
    if clock.utcoffset() != timedelta(0) or clock > datetime.now(UTC):
        raise ValueError("financial source clock must be observed UTC")
    return clock


def _metadata(value: dict[str, Any]) -> tuple[dict[str, Any], FilingProfile]:
    identifier = value.get("selected_announcement_id")
    if identifier not in FILINGS:
        raise ValueError("financial filing is outside the reviewed source epoch")
    profile = FILINGS[identifier]
    issuer = _issuer(value["identity_response"], "000001.SZ")
    if value["request"] != query_request("000001.SZ", profile.publication_date, profile.publication_date, issuer):
        raise ValueError("financial metadata query differs from original publication day")
    rows = _query_rows(value["response"], "000001.SZ", profile.publication_date, profile.publication_date)
    selected = [row for row in rows if row["announcementId"] == identifier]
    if len(selected) != 1 or selected[0]["announcementTitle"] != profile.title:
        raise ValueError("financial filing identity/title is missing or revised")
    if not _clock(value["capture_started_at"]) <= _clock(value["capture_completed_at"]):
        raise ValueError("financial metadata clocks reversed")
    return selected[0], profile


def selected_pdf_pages(body: bytes, first: int) -> list[str]:
    """Resource-bounded isolated parser; the P10 100-page contract is unchanged."""
    if not body.startswith(b"%PDF-") or len(body) > 4_194_304 or type(first) is not int or not 0 <= first < 299:
        raise ValueError("financial PDF input outside budget")
    try:
        with subprocess.Popen([sys.executable, "-I", "-m", "ashare_decision_engine.data.financial_pdf_worker", str(first)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            stopped = threading.Event()
            over_budget = threading.Event()

            def monitor_memory() -> None:
                while not stopped.wait(0.1):
                    if sys.platform != "darwin":
                        continue
                    try:
                        rss = subprocess.run(["/bin/ps", "-o", "rss=", "-p", str(process.pid)],
                                             capture_output=True, timeout=1, check=False)
                        if rss.returncode == 0 and int(rss.stdout.strip() or b"0") > 768 * 1024:
                            over_budget.set()
                            process.kill()
                            return
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        over_budget.set()
                        process.kill()
                        return

            watchdog = threading.Thread(target=monitor_memory, daemon=True)
            watchdog.start()
            try:
                # A single communicate call must finish writing the large stdin.
                # Retrying it with input=None after a short timeout can strand
                # unwritten PDF bytes while the child waits for stdin EOF.
                output, _ = process.communicate(input=body, timeout=15)
                if over_budget.is_set() or process.returncode != 0 or len(output) > 250_000:
                    raise ValueError("financial PDF parser failed or exceeded budget")
            finally:
                stopped.set()
                if process.poll() is None:
                    process.kill()
                    process.communicate()
                watchdog.join(timeout=2)
        pages = json.loads(output)
        if type(pages) is not list or len(pages) != 2 or any(type(page) is not str for page in pages):
            raise ValueError("financial parser output shape differs")
        return pages
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        raise ValueError("financial PDF parser unavailable or timed out") from None


def _amount(text: str) -> str:
    if (text.startswith("(") != text.endswith(")") or text.startswith("(-")
        or len(text) > 24):
        raise ValueError("ambiguous financial amount")
    negative = text.startswith("(")
    number = int(text.strip("()").replace(",", ""))
    return str(-number if negative else number)


def table_values(pages: list[str], profile: FilingProfile) -> dict[str, str]:
    if (type(pages) is not list or len(pages) != 2 or any(type(page) is not str for page in pages)
        or sum(map(len, pages)) > 40_000
        or hashlib.sha256(canonical_bytes(pages)).hexdigest() != profile.page_text_sha256):
        raise ValueError("financial table text differs from the reviewed PDF/parser binding")
    flat = [re.sub(r"\s+", "", page) for page in pages]
    if any("合并利润表" not in page or "金额单位均为人民币百万元" not in page or "本集团" not in page for page in flat):
        raise ValueError("consolidation scope or explicit currency/unit header differs")
    year = profile.period_end.year
    heading = f"{year}年度" if profile.period_end.month == 12 else f"截至{year}年6月30日止六个月期间"
    columns = f"{year}年度{year-1}年度" if profile.period_end.month == 12 else f"{year}年{year-1}年"
    column_pattern = re.compile(rf"(?:附注[一二三四五六七八九十]+)?{re.escape(columns)}")
    column_lines = [line for line in pages[0].splitlines() if column_pattern.fullmatch(re.sub(r"\s+", "", line))]
    if heading not in flat[0] or len(column_lines) != 1:
        raise ValueError("financial period or current/comparative column order differs")
    values = {}
    for field, label in METRIC_LABELS.items():
        pattern = re.compile(rf"^\s*{re.escape(label)}\s+({_NUMBER})\s+({_NUMBER})\s*$")
        matches = [match for line in pages[0].splitlines() if (match := pattern.fullmatch(line))]
        if len(matches) != 1:
            raise ValueError("required financial row missing, duplicated or ambiguous")
        values[field] = _amount(matches[0][1])
    return values


def project(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    if set(payload) != {"profile", "parser", "unit_dictionary", "documents", "observed_at"} or (
        payload["profile"] != PROFILE or payload["parser"] != PARSER or payload["unit_dictionary"] != UNIT_DICTIONARY
    ):
        raise ValueError("financial evidence profile differs")
    observed = _clock(payload["observed_at"])
    documents = payload["documents"]
    if type(documents) is not list or len(documents) != len(FILINGS):
        raise ValueError("financial evidence requires the complete reviewed filing cohort")
    seen, rows = set(), []
    for value in documents:
        if set(value) != {"metadata", "document_sha256", "byte_size", "selected_pages", "download_started_at", "download_completed_at"}:
            raise ValueError("financial source closure shape differs")
        source, profile = _metadata(value["metadata"])
        identifier = source["announcementId"]
        if identifier in seen or value["document_sha256"] != profile.document_sha256:
            raise ValueError("duplicate or changed original financial document")
        seen.add(identifier)
        if (type(value["byte_size"]) is not int or value["byte_size"] != profile.byte_size
            or not _clock(value["metadata"]["capture_completed_at"]) <= _clock(value["download_started_at"]) <= _clock(value["download_completed_at"]) <= observed):
            raise ValueError("financial capture size or clocks differ")
        values = table_values(value["selected_pages"], profile)
        rows.append({"symbol": "000001.SZ", "document_id": identifier, "document_sha256": profile.document_sha256,
                     "source_url": document_url(source), "source_pdf_page": profile.first_page_index + 1,
                     "period_end": str(profile.period_end), "publication_date": str(profile.publication_date),
                     "source_unit": "CNY_MILLION", **values})
    if seen != set(FILINGS):
        raise ValueError("financial filing cohort differs")
    return tuple(sorted(rows, key=lambda row: row["period_end"]))


def source_result(payload: dict[str, Any]) -> ProviderResult:
    rows = project(payload)
    identity = hashlib.sha256(canonical_bytes(payload)).hexdigest()
    run = "cninfo-financial-" + identity
    request = DataRequest(dataset=DatasetName.FUNDAMENTAL_PIT, request_id=run, symbols=("000001.SZ",),
                          start_date=min(p.period_end for p in FILINGS.values()), end_date=max(p.period_end for p in FILINGS.values()), options=payload)
    return ProviderResult(provider="cninfo", dataset=DatasetName.FUNDAMENTAL_PIT, request=request,
        request_id=run, request_fingerprint=request_fingerprint(request), observed_at=_clock(payload["observed_at"]),
        source_columns=tuple(sorted(rows[0])), source_schema_version="cninfo.pinned-income.source.v1",
        source_header_evidence=SourceHeaderEvidence.OBSERVED, rows=rows,
        warnings=("BOUNDED_ORIGINAL_FILINGS_ONLY", "CORRECTION_POPULATION_NOT_ATTESTED", "CANONICAL_FUNDAMENTAL_ADMISSION_PENDING"))


def capture(metadata: tuple[dict[str, Any], ...], *, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    if len(metadata) != len(FILINGS):
        raise ValueError("complete original financial metadata required")
    prepared = [(_metadata(value), value) for value in metadata]
    if len({source[0]["announcementId"] for source, _ in prepared}) != len(FILINGS):
        raise ValueError("duplicate financial metadata")
    documents = []
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False, transport=transport) as client:
        for (source, profile), value in prepared:
            began = datetime.now(UTC)
            with client.stream("GET", document_url(source)) as response:
                body = _read(response, limit=4_194_304)
            digest = hashlib.sha256(body).hexdigest()
            if not body.startswith(b"%PDF-") or digest != profile.document_sha256 or len(body) != profile.byte_size:
                raise ValueError("original financial PDF changed; a new source profile is required")
            pages = selected_pdf_pages(body, profile.first_page_index)
            table_values(pages, profile)
            documents.append({"metadata": value, "document_sha256": digest, "byte_size": len(body),
                              "selected_pages": pages, "download_started_at": began.isoformat(),
                              "download_completed_at": datetime.now(UTC).isoformat()})
    payload = {"profile": PROFILE, "parser": PARSER, "unit_dictionary": UNIT_DICTIONARY,
               "documents": documents, "observed_at": datetime.now(UTC).isoformat()}
    project(payload)
    return payload
