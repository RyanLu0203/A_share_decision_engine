"""Replay a bounded public SDK capture without discarding its native closure.

This profile supplies unadjusted bars only. Binary ST flags, current identities
and dated factor events remain native supporting observations, not P1 facts.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.data.security_master import Exchange
from ashare_decision_engine.data.trading_calendar import TradingSessionRecord

PROFILE = "baostock.observed-unadjusted-bundle.v1"
SOURCE_SCHEMA = "baostock.sdk17.observed-unadjusted.v1"
SDK_VERSION = "0.9.4"
DAILY_FIELDS = (
    "date",
    "code",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
    "adjustflag",
    "turn",
    "tradestatus",
    "peTTM",
    "pbMRQ",
    "psTTM",
    "pcfNcfTTM",
    "isST",
)
_FIELDS = {
    "daily": DAILY_FIELDS,
    "identity": ("code", "code_name", "ipoDate", "outDate", "type", "status"),
    "factors": ("code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"),
}
SDK_PINS = {
    "common/contants.py": "03db3240d1a7cc93fe7463a6162f3fe5de171e7f88b49a05f964d46acc6231bc",
    "data/resultset.py": "70882a035bc9c20991255d5495c31f68fabc923d313cd35652c33563141797a6",
    "security/history.py": "fe653aa09c0f07e9f9479407c8f2f5455b4ec60c3a9571c652cd9343f7d0094f",
}
SHANGHAI = ZoneInfo("Asia/Shanghai")


def source_clock(value: Any) -> datetime:
    if type(value) is not str:
        raise ValueError("public source clock must be explicit UTC")
    clock = datetime.fromisoformat(value)
    if clock.utcoffset() != timedelta(0) or clock > datetime.now(UTC):
        raise ValueError("public source clock must be observed UTC")
    return clock


def _day(value: Any) -> date:
    if type(value) is not str or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise ValueError("public source date must be ISO")
    return date.fromisoformat(value)


def _digest(value: Any) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def capture_rows(capture: dict[str, Any]) -> tuple[tuple[dict[str, Any], ...], date, date]:
    """Check decoded query/page evidence; no SDK import or network invocation."""
    expected = {
        "format",
        "capture_started_at",
        "capture_completed_at",
        "sdk_version",
        "sdk_source",
        "sdk_source_files",
        "sdk_per_page_count",
        "sdk_diagnostic_sha256",
        "anonymous",
        "login_result_code",
        "queries",
        "canonical_published",
        "source_acceptance_granted",
        "historical_pit_authorized",
        "p3_complete",
        "execution_authorized",
    }
    if (
        set(capture) != expected
        or capture["format"] != "baostock.public-market-source-candidates.v1"
        or capture["sdk_version"] != SDK_VERSION
        or capture["sdk_source"] != f"https://pypi.org/project/baostock/{SDK_VERSION}/"
        or capture["anonymous"] is not True
        or capture["login_result_code"] != "0"
        or type(capture["sdk_per_page_count"]) is not int
        or capture["sdk_per_page_count"] != 2000
        or not _digest(capture["sdk_diagnostic_sha256"])
        or any(
            capture[k] is not False
            for k in (
                "canonical_published",
                "source_acceptance_granted",
                "historical_pit_authorized",
                "p3_complete",
                "execution_authorized",
            )
        )
    ):
        raise ValueError("unaccepted public source capture profile")
    began, completed = (
        source_clock(capture[k]) for k in ("capture_started_at", "capture_completed_at")
    )
    if began > completed:
        raise ValueError("public source clocks reversed")
    files = capture["sdk_source_files"]
    if not isinstance(files, list) or not 3 <= len(files) <= 200:
        raise ValueError("public SDK source hashes missing")
    pins = {}
    for item in files:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "sha256"}
            or type(item["path"]) is not str
            or ".." in item["path"]
            or item["path"].startswith("/")
            or item["path"] in pins
            or not _digest(item["sha256"])
        ):
            raise ValueError("public SDK source hashes changed")
        pins[item["path"]] = item["sha256"]
    if any(pins.get(name) != digest for name, digest in SDK_PINS.items()):
        raise ValueError("public SDK source pins changed")
    queries = capture["queries"]
    if (
        not isinstance(queries, list)
        or len(queries) != 3
        or any(not isinstance(q, dict) for q in queries)
        or [q.get("kind") for q in queries] != ["daily", "identity", "factors"]
    ):
        raise ValueError("public source query closure changed")
    request = queries[0]["request"]
    start, end = _day(request["start_date"]), _day(request["end_date"])
    if not date(2005, 1, 1) <= start <= end or (end - start).days > 366:
        raise ValueError("public daily profile requires bounded modern scope")
    local_start = began.astimezone(SHANGHAI)
    if end > local_start.date() or (
        end == local_start.date() and local_start.time() < time(15, 30)
    ):
        raise ValueError("public quote capture precedes session close")
    requests = {
        "daily": (
            "query_history_k_data_plus",
            {
                "code": "sz.000001",
                "fields": ",".join(DAILY_FIELDS),
                "start_date": str(start),
                "end_date": str(end),
                "frequency": "d",
                "adjustflag": "3",
            },
        ),
        "identity": ("query_stock_basic", {"code": "sz.000001"}),
        "factors": (
            "query_adjust_factor",
            {"code": "sz.000001", "start_date": "1991-04-03", "end_date": str(end)},
        ),
    }
    previous = began
    for query in queries:
        kind = query["kind"]
        method, scope = requests[kind]
        fields = _FIELDS[kind]
        if (
            set(query)
            != {
                "kind",
                "method",
                "request",
                "capture_started_at",
                "capture_completed_at",
                "initial_page",
                "status",
                "source_fields",
                "rows",
                "row_count",
                "terminal_short_page",
                "final_result_code",
            }
            or query["method"] != method
            or query["request"] != scope
            or query["source_fields"] != list(fields)
            or query["status"] != "CAPTURED_CANDIDATE"
            or query["terminal_short_page"] is not True
            or query["final_result_code"] != "0"
        ):
            raise ValueError("public source query request/result changed")
        qstart, qend = (
            source_clock(query[k]) for k in ("capture_started_at", "capture_completed_at")
        )
        if not previous <= qstart <= qend <= completed:
            raise ValueError("public source query clocks changed")
        previous = qend
        rows, count = query["rows"], query["row_count"]
        if (
            type(count) is not int
            or not 0 < count <= (1 if kind == "identity" else 200)
            or not isinstance(rows, list)
            or len(rows) != count
        ):
            raise ValueError("public source query count changed")
        page = query["initial_page"]
        if (
            not isinstance(page, dict)
            or set(page)
            != {
                "current_page",
                "per_page_count",
                "row_count",
                "method",
                "code",
                "start_date",
                "end_date",
                "frequency",
                "adjustflag",
            }
            or page["current_page"] != "1"
            or page["per_page_count"] != "2000"
            or type(page["row_count"]) is not int
            or page["row_count"] != count
            or page["method"] != method
            or page["code"] != "sz.000001"
            or page["start_date"] != scope.get("start_date", "")
            or page["end_date"] != scope.get("end_date", "")
            or page["frequency"] != scope.get("frequency", "")
            or page["adjustflag"] != ""
        ):
            raise ValueError("public source terminal page is not attested")
        if any(
            not isinstance(row, dict)
            or set(row) != set(fields)
            or any(type(v) is not str or len(v) > 200 for v in row.values())
            or row["code"] != "sz.000001"
            for row in rows
        ):
            raise ValueError("public source native fields/types changed")
    daily = queries[0]["rows"]
    dates = [_day(row["date"]) for row in daily]
    if dates != sorted(set(dates)) or any(not start <= day <= end for day in dates):
        raise ValueError("public source quote dates duplicate/outside scope")
    if any(
        row["adjustflag"] != "3" or row["tradestatus"] != "1" or row["isST"] not in {"0", "1"}
        for row in daily
    ):
        raise ValueError("public profile accepts only actual unadjusted normal-session quotes")
    return tuple(daily), start, end


def project(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    if (
        set(payload)
        != {
            "profile",
            "source_capture",
            "source_capture_sha256",
            "calendar_reference",
            "calendar_records",
            "observed_at",
            "normalized_at",
            "created_at",
            "code_version",
            "config_sha256",
        }
        or payload["profile"] != PROFILE
        or not _digest(payload["source_capture_sha256"])
        or hashlib.sha256(canonical_bytes(payload["source_capture"])).hexdigest()
        != payload["source_capture_sha256"]
        or not _digest(payload["config_sha256"])
        or type(payload["code_version"]) is not str
        or re.fullmatch(r"working-tree\.[0-9a-f]{64}", payload["code_version"]) is None
    ):
        raise ValueError("unaccepted observed public bundle")
    observed, normalized, created = (
        source_clock(payload[k]) for k in ("observed_at", "normalized_at", "created_at")
    )
    if (
        not source_clock(payload["source_capture"]["capture_completed_at"])
        <= observed
        <= normalized
        <= created
    ):
        raise ValueError("public bundle clocks reversed")
    rows, start, end = capture_rows(payload["source_capture"])
    ref = payload["calendar_reference"]
    if (
        not isinstance(ref, dict)
        or set(ref) != {"path", "sha256"}
        or not _digest(ref["sha256"])
        or type(ref["path"]) is not str
        or not ref["path"].startswith("dataset=trading_calendar/")
        or ".." in ref["path"]
    ):
        raise ValueError("public calendar reference changed")
    calendar = tuple(
        TradingSessionRecord.model_validate_json(canonical_bytes(r))
        for r in payload["calendar_records"]
    )
    selected = [
        r for r in calendar if r.exchange is Exchange.SZSE and start <= r.session_date <= end
    ]
    if (
        len(selected) != (end - start).days + 1
        or len({r.session_date for r in selected}) != len(selected)
        or any(
            r.pit.provider != "szse" or r.pit.available_at is None or r.pit.available_at > observed
            for r in selected
        )
    ):
        raise ValueError("public source calendar lacks full eligible natural-day coverage")
    expected = {r.session_date for r in selected if r.is_open}
    if not expected or {_day(row["date"]) for row in rows} != expected:
        raise ValueError("public source quotes differ from official open sessions")
    return rows


def observed_result(payload: dict[str, Any]) -> ProviderResult:
    rows = project(payload)
    _, start, end = capture_rows(payload["source_capture"])
    identity = hashlib.sha256(canonical_bytes(payload)).hexdigest()
    run_id = f"baostock-observed-{identity}"
    request = DataRequest(
        dataset=DatasetName.DAILY_BAR,
        request_id=run_id,
        start_date=start,
        end_date=end,
        symbols=("000001.SZ",),
        options=payload,
    )
    return ProviderResult(
        provider="baostock",
        dataset=DatasetName.DAILY_BAR,
        request=request,
        request_id=run_id,
        request_fingerprint=request_fingerprint(request),
        observed_at=source_clock(payload["observed_at"]),
        source_columns=DAILY_FIELDS,
        source_schema_version=SOURCE_SCHEMA,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=rows,
        warnings=(
            "BOUNDED_OBSERVED_PUBLIC_RESEARCH",
            "HISTORICAL_PIT_NOT_ATTESTED",
            "SECURITY_RISK_CLASSIFICATION_NOT_DERIVED",
            "FACTOR_POLICY_NOT_ADMITTED",
        ),
    )
