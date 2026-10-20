"""Closed quote-driven back-factor source, with native events and price checks.

The primary rows are the actual 17-field quotes, not invented daily event rows.
The distinct source schema binds their exact calendar, the original factor
events, pinned documentation and both actual adjusted-price projections.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Final

from ashare_decision_engine.data.contracts import (
    DataRequest,
    DatasetName,
    ProviderResult,
    SourceHeaderEvidence,
    request_fingerprint,
)
from ashare_decision_engine.data.providers.baostock_observed import (
    DAILY_FIELDS,
    SDK_PINS,
    capture_rows,
    project,
    source_clock,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes

PROFILE = "baostock.observed-back-factor-bundle.v1"
SOURCE_SCHEMA = "baostock.sdk17.quote-driven-back-factor.v1"
_BAR_MANIFEST_KEYS = frozenset(
    {
        "format",
        "profile",
        "normalizer",
        "input_sha256",
        "bundle_sha256",
        "capture_sha256",
        "calendar_reference",
        "bronze_reference",
        "batch_reference",
        "market_reference",
        "native_quote_rows",
        "canonical_bar_rows",
        "supporting_query_counts",
        "observed_at",
        "normalized_at",
        "created_at",
        "code_version",
        "config_sha256",
        "content_sha256",
        "report_reference",
        "canonical_published",
        "operationally_registered",
        "default_watermark_changed",
        "source_acceptance_complete",
        "p3_complete",
        "actionable",
        "execution_authorized",
    }
)
DOCUMENT_PINS: Final[tuple[tuple[str, str], ...]] = (
    ("localdatafactorInfo.md", "6cea6149e476d5e3d41ac1d470b9aed4ccd782680ebda2af3489871afade9066"),
    ("factorInfo.md", "6820224b59a62b5e96b3347e0342263f0f9fb448a00a5c4ce1e61d2857b8984b"),
    ("stockKData.md", "2a6db3b24ab21a199aa17bd949dfbe545d3279007bea1664854f9b7c20542aac"),
)


def _hash(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _digest(value: Any) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _number(value: Any) -> Decimal:
    if (
        type(value) is not str
        or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None
        or len(value) > 48
    ):
        raise ValueError("invalid public factor/price number")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid public factor/price number") from None
    if not Decimal(0) < number < Decimal("1e12"):
        raise ValueError("public factor/price number outside bounded domain")
    return number


def _documents(payload: dict[str, Any]) -> None:
    evidence = payload["documentation"]
    if not isinstance(evidence, dict) or set(evidence) != {"manifest", "sha256", "texts"}:
        raise ValueError("public factor documentation closure missing")
    manifest = evidence["manifest"]
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"format", "capture_started_at", "capture_completed_at", "documents"}
        or manifest["format"] != "baostock.primary-market-method-documents.v1"
        or evidence["sha256"] != _hash(manifest)
        or not isinstance(evidence["texts"], dict)
        or set(evidence["texts"]) != {name for name, _ in DOCUMENT_PINS}
        or not isinstance(manifest["documents"], list)
        or len(manifest["documents"]) != len(DOCUMENT_PINS)
    ):
        raise ValueError("public factor documentation manifest differs")
    began, ended = (
        source_clock(manifest[k]) for k in ("capture_started_at", "capture_completed_at")
    )
    if not began <= ended <= source_clock(payload["observed_at"]):
        raise ValueError("public documentation clocks reversed/future")
    fields = {
        "name",
        "page_url",
        "request_url",
        "request_method",
        "request_body",
        "observed_started_at",
        "observed_completed_at",
        "http_status",
        "content_type",
        "byte_size",
        "sha256",
        "path",
    }
    previous = began
    for item, (name, digest) in zip(manifest["documents"], DOCUMENT_PINS, strict=True):
        text = evidence["texts"][name]
        if (
            not isinstance(item, dict)
            or set(item) != fields
            or item["name"] != name
            or item["sha256"] != digest
            or type(text) is not str
            or not 1 <= len(text.encode()) <= 131_072
            or hashlib.sha256(text.encode()).hexdigest() != digest
            or item["page_url"] != f"https://www.baostock.com/mainContent?file={name}"
            or item["request_url"] != f"https://www.baostock.com/helpdocs/api/markdown/{name}"
            or item["request_method"] != "POST"
            or item["request_body"] != "{}"
            or type(item["http_status"]) is not int
            or item["http_status"] != 200
            or item["content_type"] != "text/plain;charset=UTF-8"
            or type(item["byte_size"]) is not int
            or item["byte_size"] != len(text.encode())
            or type(item["path"]) is not str
            or ".." in item["path"]
            or not item["path"].endswith(f"baostock-official-method-{digest}.md")
        ):
            raise ValueError("pinned public documentation bytes/metadata differ")
        first, last = (
            source_clock(item[k]) for k in ("observed_started_at", "observed_completed_at")
        )
        if not previous <= first <= last <= ended:
            raise ValueError("public documentation observation sequence differs")
        previous = last


def _verification(
    payload: dict[str, Any], rows: tuple[dict[str, Any], ...], selected: tuple[dict[str, Any], ...]
) -> None:
    source = payload["verification_capture"]
    original = payload["quote_bundle"]["source_capture"]
    if (
        not isinstance(source, dict)
        or set(source) != set(original)
        or source["format"] != "baostock.adjusted-price-method-candidates.v1"
        or payload["verification_sha256"] != _hash(source)
        or source["sdk_version"] != original["sdk_version"]
        or source["sdk_source"] != original["sdk_source"]
        or source["sdk_source_files"] != original["sdk_source_files"]
        or type(source["sdk_per_page_count"]) is not int
        or source["sdk_per_page_count"] != 2000
        or source["anonymous"] is not True
        or source["login_result_code"] != "0"
        or not _digest(source["sdk_diagnostic_sha256"])
        or any(
            source[k] is not False
            for k in (
                "canonical_published",
                "source_acceptance_granted",
                "historical_pit_authorized",
                "p3_complete",
                "execution_authorized",
            )
        )
        or not isinstance(source["queries"], list)
        or len(source["queries"]) != 2
    ):
        raise ValueError("public adjusted-price verification closure differs")
    pins = {item["path"]: item["sha256"] for item in source["sdk_source_files"]}
    if any(pins.get(name) != digest for name, digest in SDK_PINS.items()):
        raise ValueError("public verification SDK pins differ")
    began, ended = (source_clock(source[k]) for k in ("capture_started_at", "capture_completed_at"))
    if (
        not source_clock(original["capture_completed_at"])
        <= began
        <= ended
        <= source_clock(payload["observed_at"])
    ):
        raise ValueError("public verification observation clocks differ")
    previous = began
    for query, kind, flag, field in zip(
        source["queries"],
        ("back_adjusted", "fore_adjusted"),
        ("1", "2"),
        ("backAdjustFactor", "foreAdjustFactor"),
        strict=True,
    ):
        expected_request = {**original["queries"][0]["request"], "adjustflag": flag}
        if (
            not isinstance(query, dict)
            or set(query) != set(original["queries"][0])
            or query["kind"] != kind
            or query["method"] != "query_history_k_data_plus"
            or query["request"] != expected_request
            or query["source_fields"] != list(DAILY_FIELDS)
            or query["status"] != "CAPTURED_CANDIDATE"
            or query["terminal_short_page"] is not True
            or query["final_result_code"] != "0"
            or type(query["row_count"]) is not int
            or query["row_count"] != len(rows)
            or not isinstance(query["rows"], list)
            or len(query["rows"]) != len(rows)
            or type(query["initial_page"].get("row_count")) is not int
            or query["initial_page"] != original["queries"][0]["initial_page"]
        ):
            raise ValueError("public adjusted-price page/count/request differs")
        first, last = (
            source_clock(query[k]) for k in ("capture_started_at", "capture_completed_at")
        )
        if not previous <= first <= last <= ended:
            raise ValueError("public verification query clocks differ")
        previous = last
        with localcontext() as context:
            context.prec = 80
            for raw, event, adjusted in zip(rows, selected, query["rows"], strict=True):
                if (
                    not isinstance(adjusted, dict)
                    or set(adjusted) != set(DAILY_FIELDS)
                    or any(type(v) is not str or len(v) > 200 for v in adjusted.values())
                    or adjusted["adjustflag"] != flag
                ):
                    raise ValueError("public adjusted-price native shape differs")
                for name in DAILY_FIELDS:
                    if name in {"open", "high", "low", "close", "preclose"}:
                        if _number(raw[name]) * _number(event[field]) != _number(adjusted[name]):
                            raise ValueError(
                                "public factor does not exactly reconstruct actual adjusted price"
                            )
                    elif name != "adjustflag" and raw[name] != adjusted[name]:
                        raise ValueError("public nonprice verification field differs")


def selected_events(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    if (
        not isinstance(payload, dict)
        or set(payload)
        != {
            "profile",
            "quote_bundle",
            "bar_manifest",
            "bar_reference",
            "verification_capture",
            "verification_sha256",
            "documentation",
            "observed_at",
            "normalized_at",
            "created_at",
            "code_version",
            "config_sha256",
        }
        or payload["profile"] != PROFILE
        or not _digest(payload["config_sha256"])
        or type(payload["code_version"]) is not str
        or re.fullmatch(r"working-tree\.[0-9a-f]{64}", payload["code_version"]) is None
    ):
        raise ValueError("unaccepted public back-factor bundle")
    rows = project(payload["quote_bundle"])
    observed, normalized, created = (
        source_clock(payload[k]) for k in ("observed_at", "normalized_at", "created_at")
    )
    if not source_clock(payload["quote_bundle"]["created_at"]) <= observed <= normalized <= created:
        raise ValueError("public factor bundle clocks reversed")
    parent, ref = payload["bar_manifest"], payload["bar_reference"]
    if (
        not isinstance(parent, dict)
        or set(parent) != _BAR_MANIFEST_KEYS
        or not isinstance(ref, dict)
        or set(ref) != {"path", "sha256"}
        or ref["sha256"] != _hash(parent)
        or ref["path"]
        != f"_metadata/public-bar-normalizations/provider=baostock/normalization_sha256={ref['sha256']}/manifest.json"
        or parent.get("format") != "baostock.observed-public-bars-normalization.v1"
        or parent.get("profile") != "baostock.observed-unadjusted-bundle.v1"
        or parent.get("normalizer") != "baostock.sdk17.observed-unadjusted.primary-in-scope.v1"
        or parent.get("bundle_sha256") != _hash(payload["quote_bundle"])
        or parent.get("capture_sha256") != payload["quote_bundle"]["source_capture_sha256"]
        or parent.get("calendar_reference") != payload["quote_bundle"]["calendar_reference"]
        or type(parent.get("canonical_bar_rows")) is not int
        or parent["canonical_bar_rows"] != len(rows)
        or type(parent.get("native_quote_rows")) is not int
        or parent["native_quote_rows"] != len(rows)
        or any(
            parent.get(k) != payload["quote_bundle"][k]
            for k in (
                "observed_at",
                "normalized_at",
                "created_at",
                "code_version",
                "config_sha256",
            )
        )
        or parent.get("supporting_query_counts")
        != {
            q["kind"]: q["row_count"]
            for q in payload["quote_bundle"]["source_capture"]["queries"]
            if q["kind"] != "daily"
        }
        or parent.get("canonical_published") is not True
        or any(
            parent.get(k) is not False
            for k in (
                "operationally_registered",
                "default_watermark_changed",
                "source_acceptance_complete",
                "p3_complete",
                "actionable",
                "execution_authorized",
            )
        )
    ):
        raise ValueError("public factor raw-quote normalization parent differs")
    original = payload["quote_bundle"]["source_capture"]
    _, _, end = capture_rows(original)
    events = original["queries"][2]["rows"]
    dates = [row["dividOperateDate"] for row in events]
    if (
        not events
        or dates != sorted(set(dates))
        or dates[0] != "1991-04-03"
        or any(
            re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) is None or date.fromisoformat(d) > end
            for d in dates
        )
        or events[0]["backAdjustFactor"] != "1.000000"
        or events[0]["adjustFactor"] != "1.000000"
    ):
        raise ValueError("public factor event dates/initial anchor differ")
    for event in events:
        for name in ("foreAdjustFactor", "backAdjustFactor", "adjustFactor"):
            if re.fullmatch(r"[0-9]+\.[0-9]{6}", event[name]) is None:
                raise ValueError("public factor event precision differs")
            _number(event[name])
    selected = tuple(
        max(
            (event for event in events if event["dividOperateDate"] <= row["date"]),
            key=lambda event: event["dividOperateDate"],
        )
        for row in rows
    )
    _documents(payload)
    _verification(payload, rows, selected)
    return selected


def factor_result(payload: dict[str, Any]) -> ProviderResult:
    selected_events(payload)
    rows, start, end = capture_rows(payload["quote_bundle"]["source_capture"])
    run_id = "baostock-back-factor-" + _hash(payload)
    request = DataRequest(
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request_id=run_id,
        start_date=start,
        end_date=end,
        symbols=("000001.SZ",),
        options=payload,
    )
    return ProviderResult(
        provider="baostock",
        dataset=DatasetName.ADJUSTMENT_FACTOR,
        request=request,
        request_id=run_id,
        request_fingerprint=request_fingerprint(request),
        observed_at=source_clock(payload["observed_at"]),
        source_columns=DAILY_FIELDS,
        source_schema_version=SOURCE_SCHEMA,
        source_header_evidence=SourceHeaderEvidence.OBSERVED,
        rows=rows,
        warnings=(
            "NATIVE_QUOTES_DRIVE_FACTOR_INTERVAL_SELECTION",
            "ORIGINAL_EVENT_COUNT_RETAINED_SEPARATELY",
            "PROVIDER_PRICE_FACTOR_NOT_INVESTOR_TOTAL_RETURN",
            "HISTORICAL_PIT_NOT_ATTESTED",
        ),
    )
