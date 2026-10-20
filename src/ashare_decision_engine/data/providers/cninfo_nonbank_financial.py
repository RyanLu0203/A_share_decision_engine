"""Closed original nonbank statement epoch, separate from the bank parser.

Only the current columns become source rows. Comparative columns remain part
of the pinned text, never new originals for their earlier reporting periods.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.cninfo_financial import PARSER, SHANGHAI
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

PROFILE = "cninfo.001356-original-statements-evidence.v1"
SCHEMA = "cninfo.pinned-nonbank-statements.source.v1"
UNIT_DICTIONARY = "cninfo.consolidated-statements-cny-yuan.v1"


@dataclass(frozen=True)
class NonbankFilingProfile:
    title: str
    period_end: date
    publication_date: date
    document_sha256: str
    byte_size: int
    # Zero-based first page indexes, with exact two-page layout-text hashes.
    page_pairs: tuple[tuple[int, str], ...]
    # Metric field, pair index, and exact source-row label expression.
    metrics: tuple[tuple[str, int, str], ...]


_INCOME = (
    ("revenue_cny", r"其中：营业收入"),  # noqa: RUF001
    ("operating_profit_cny", r"三、营业利润（亏损以[“][－—-][”]号填列）"),  # noqa: RUF001
    ("consolidated_net_profit_cny", r"五、净利润（净亏损以[“][－—-][”]号填列）"),  # noqa: RUF001
    ("attributable_net_profit_cny", r"1\.归属于母公司股东的净利润(?:（净亏损以[“][－—-][”]号填列）)?"),  # noqa: RUF001
)
FILINGS = {
    "1225118080": NonbankFilingProfile(
        "2025年年度报告", date(2025, 12, 31), date(2026, 4, 18),
        "10d4ed3cf2cb511546df20c5fc981dd9bbde51053215ab9552807eb269aad5ea", 1_311_129,
        ((86, "e168c52dc5b12e9a3984935cd25f5ea8a29394101bca7369e0ca1661390b9fa8"),
         (88, "e37b5cfa4b0cd65f026750313029a3c92e6d9ef4714a2362b8cefc6b7ab97807"),
         (92, "2bb858ffb355b7b15c7915c75e75c1a29694457e7daa443f16c6f6d1959cf3b3"),
         (95, "e7e70243c45f7e14b50b89d049bbb4b06a56f0ae3697c595b8f6326eb3abeb6b")),
        (("total_assets_cny", 88, "资产总计"),
         *((field, 92, label) for field, label in _INCOME),
         ("operating_cash_flow_net_cny", 95, "经营活动产生的现金流量净额")),
    ),
    "1225524739": NonbankFilingProfile(
        "2026年半年度报告", date(2026, 6, 30), date(2026, 8, 29),
        "a7f8233e0cbcf4f1004719a4ca8f6afc95a5ceda758c254d7a988e4392c47e6a", 820_351,
        ((41, "db0441cc7e2937441f6946b7d17485cfdfbc55272b7b2fdd9843ee06a9dfc64d"),
         (46, "8559272626179c1dcd03e67e12238f3e93de31cad4aacbad073a452d2e917d3c"),
         (49, "55fbd6150e1d9f306dda96f81fe5a14c9f2f1fa9e84ce2721f9ac7d5ba906130")),
        (("total_assets_cny", 41, "资产总计"),
         *((field, 46, label) for field, label in _INCOME),
         ("operating_cash_flow_net_cny", 49, "经营活动产生的现金流量净额")),
    ),
}
METRIC_FIELDS = tuple(sorted(field for field, _, _ in FILINGS["1225118080"].metrics))
SOURCE_COLUMNS = tuple(sorted(("symbol", "document_id", "document_sha256", "source_url",
    "period_end", "publication_date", "source_unit", *METRIC_FIELDS)))
_NUMBER = r"-?(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)\.\d{2}"


def clock(value: Any) -> datetime:
    if type(value) is not str:
        raise ValueError("nonbank source clock must be explicit UTC")
    result = datetime.fromisoformat(value)
    if result.utcoffset() != UTC.utcoffset(result) or result > datetime.now(UTC):
        raise ValueError("nonbank source clock must be observed UTC")
    return result


def selected_values(value: dict[str, Any], profile: NonbankFilingProfile) -> dict[str, str]:
    pairs = value["selected_page_pairs"]
    if type(pairs) is not list or len(pairs) != len(profile.page_pairs):
        raise ValueError("nonbank statement page cohort differs")
    pages_by_index: dict[int, list[str]] = {}
    for pair, (first, digest) in zip(pairs, profile.page_pairs, strict=True):
        if (set(pair) != {"first_page_index", "pages"} or type(pair["first_page_index"]) is not int
            or pair["first_page_index"] != first or type(pair["pages"]) is not list
            or len(pair["pages"]) != 2 or any(type(p) is not str for p in pair["pages"])
            or sum(map(len, pair["pages"])) > 40_000
            or hashlib.sha256(canonical_bytes(pair["pages"])).hexdigest() != digest):
            raise ValueError("nonbank selected page/parser binding differs")
        pages_by_index[first] = pair["pages"]
    text = "".join(re.sub(r"\s+", "", p) for pair in pairs for p in pair["pages"])
    if not all(label in text for label in ("合并资产负债表", "合并利润表", "合并现金流量表", "单位：元")):  # noqa: RUF001
        raise ValueError("nonbank consolidation or native yuan unit differs")
    values = {}
    for field, first, label in profile.metrics:
        pattern = re.compile(rf"\s*{label}\s+({_NUMBER})\s+({_NUMBER})\s*")
        matches = [m for page in pages_by_index[first] for line in page.splitlines()
                   if (m := pattern.fullmatch(line))]
        if len(matches) != 1:
            raise ValueError("nonbank metric row missing, duplicated or ambiguous")
        # Never select or annualize the second, comparative column.
        values[field] = format(Decimal(matches[0][1].replace(",", "")), "f")
    return values


def source_result(payload: dict[str, Any]) -> ProviderResult:
    if (set(payload) != {"profile", "parser", "unit_dictionary", "documents", "observed_at"}
        or payload["profile"] != PROFILE or payload["parser"] != PARSER
        or payload["unit_dictionary"] != UNIT_DICTIONARY):
        raise ValueError("nonbank source epoch differs")
    observed = clock(payload["observed_at"])
    docs = payload["documents"]
    if type(docs) is not list or len(docs) != len(FILINGS):
        raise ValueError("nonbank source requires both original filings")
    rows, seen = [], set()
    for value in docs:
        if set(value) != {"metadata", "metadata_observed_at", "document_sha256", "byte_size",
                          "selected_page_pairs", "download_started_at", "download_completed_at"}:
            raise ValueError("nonbank source document closure differs")
        m = value["metadata"]
        identifier = m.get("announcementId")
        if identifier not in FILINGS or identifier in seen:
            raise ValueError("nonbank filing identifier is duplicate or unreviewed")
        seen.add(identifier)
        profile = FILINGS[identifier]
        if (m.get("secCode") != "001356" or m.get("orgId") != "9900056292"
            or m.get("announcementTitle") != profile.title or m.get("adjunctType") != "PDF"
            or m.get("adjunctUrl") != f"finalpage/{profile.publication_date}/{identifier}.PDF"
            or type(m.get("announcementTime")) is not int
            or datetime.fromtimestamp(m["announcementTime"] / 1000, UTC).astimezone(SHANGHAI).date()
            != profile.publication_date):
            raise ValueError("nonbank metadata issuer/title/publication differs")
        if (value["document_sha256"] != profile.document_sha256 or type(value["byte_size"]) is not int
            or value["byte_size"] != profile.byte_size
            or not clock(value["metadata_observed_at"]) <= clock(value["download_started_at"])
            <= clock(value["download_completed_at"]) <= observed):
            raise ValueError("nonbank document bytes or source clocks differ")
        values = selected_values(value, profile)
        rows.append({"symbol": "001356.SZ", "document_id": identifier,
            "document_sha256": profile.document_sha256,
            "source_url": "https://static.cninfo.com.cn/" + m["adjunctUrl"],
            "period_end": str(profile.period_end), "publication_date": str(profile.publication_date),
            "source_unit": "CNY_YUAN", **values})
    digest = hashlib.sha256(canonical_bytes(payload)).hexdigest()
    run_id = "cninfo-nonbank-" + digest
    request = DataRequest(dataset=DatasetName.FUNDAMENTAL_PIT, request_id=run_id,
        symbols=("001356.SZ",), start_date=min(p.period_end for p in FILINGS.values()),
        end_date=max(p.period_end for p in FILINGS.values()), options=payload)
    return ProviderResult(provider="cninfo", dataset=DatasetName.FUNDAMENTAL_PIT, request=request,
        request_id=run_id, request_fingerprint=request_fingerprint(request), observed_at=observed,
        source_columns=SOURCE_COLUMNS, source_schema_version=SCHEMA,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=tuple(sorted(rows, key=lambda row: row["period_end"])),
        warnings=("BOUNDED_ORIGINAL_FILINGS_ONLY", "COMPARATIVES_NOT_NEW_ORIGINALS",
                  "CORRECTION_POPULATION_NOT_ATTESTED", "CANONICAL_FUNDAMENTAL_ADMISSION_PENDING"))
