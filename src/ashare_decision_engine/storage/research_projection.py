"""Typed projections of replayed public receipts, outside the accepted market datasets.

Receipt replay supplies the authoritative field choices and the actual review clock.
No publication or availability time is inferred from a trading or announcement date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pyarrow as pa

from ashare_decision_engine.data.quote_review import (
    FIELDS,
    LEGACY_POLICY,
    is_monthly_stock,
)
from ashare_decision_engine.data.quote_review import (
    POLICY as QUOTE_POLICY,
)
from ashare_decision_engine.data.research_review import POLICY as STOCK_POLICY
from ashare_decision_engine.orchestration.monthly_review import POLICY as MONTH_POLICY
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

_TEXT = pa.string()
_CLOCK = pa.timestamp("us", tz="UTC")
_DAY = pa.date32()
_FLAG = pa.bool_()
_NUMBER = pa.decimal128(38, 12)
_SUPPORT = pa.list_(pa.field("element", _TEXT, nullable=False))
_POLICIES = {
    "quote": {QUOTE_POLICY, LEGACY_POLICY},
    "stock": {STOCK_POLICY},
    "month": {MONTH_POLICY},
}
_MONTH_FIELDS = {"close_cny", "pe_ttm", "pb_mrq", "ps_ttm", "total_market_cap_cny"}


def _schema(*columns: pa.Field) -> pa.Schema:
    return pa.schema(
        [
            pa.field("receipt_sha256", _TEXT, nullable=False),
            pa.field("kind", _TEXT, nullable=False),
            pa.field("policy", _TEXT, nullable=False),
            pa.field("status", _TEXT, nullable=False),
            pa.field("month", _TEXT),
            pa.field("symbol", _TEXT),
            pa.field("trade_date", _DAY),
            pa.field("observed_at", _CLOCK, nullable=False),
            pa.field("available_at", _CLOCK, nullable=False),
            pa.field("policy_use_authorized", _FLAG, nullable=False),
            *columns,
        ]
    )


SCHEMAS: dict[str, pa.Schema] = {
    "attempts": _schema(
        pa.field("sequence", pa.int32(), nullable=False),
        pa.field("provider", _TEXT, nullable=False),
        pa.field("endpoint", _TEXT, nullable=False),
        pa.field("identity_endpoint", _TEXT),
        pa.field("started_at", _CLOCK, nullable=False),
        pa.field("elapsed_ms", pa.int64(), nullable=False),
        pa.field("error", _TEXT),
    ),
    "metrics": _schema(
        pa.field("board", _TEXT),
        pa.field("category", _TEXT, nullable=False),
        pa.field("field", _TEXT, nullable=False),
        pa.field("value", _NUMBER, nullable=False),
        pa.field("unit", _TEXT, nullable=False),
        pa.field("provider", _TEXT, nullable=False),
        pa.field("support", _SUPPORT, nullable=False),
        pa.field("single_source", _FLAG, nullable=False),
    ),
    "quality": _schema(
        pa.field("issue", _TEXT, nullable=False),
        pa.field("provider", _TEXT),
        pa.field("field", _TEXT),
        pa.field("detail", _TEXT),
    ),
    "calendar": _schema(
        pa.field("calendar_date", _DAY, nullable=False),
        pa.field("provider", _TEXT, nullable=False),
        pa.field("is_open", _FLAG, nullable=False),
        pa.field("confirmed", _FLAG, nullable=False),
    ),
    "universe": _schema(
        pa.field("board", _TEXT, nullable=False),
        pa.field("is_trading", _FLAG, nullable=False),
        pa.field("provider", _TEXT, nullable=False),
    ),
    "disclosures": _schema(
        pa.field("announcement_id", _TEXT, nullable=False),
        pa.field("published_date", _DAY, nullable=False),
        pa.field("title", _TEXT, nullable=False),
        pa.field("url", _TEXT, nullable=False),
        pa.field("provider", _TEXT, nullable=False),
    ),
}


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("research timestamp requires an offset")
    return stamp.astimezone(UTC)


def _board(symbol: str) -> str | None:
    if not is_monthly_stock(symbol):
        return None
    if symbol.startswith("30"):
        return "chiNext"
    return "star" if symbol.startswith("688") else "main"


def _category(field: str, provider: str) -> str:
    if field in FIELDS:
        return "quote"
    if provider in {"chinabond", "us_treasury"}:
        return "rates"
    if provider.endswith("_margin"):
        return "margin"
    if provider == "eastmoney_flow":
        return "order_flow"
    return "valuation"


def _unit(field: str) -> str:
    if field in {"pe_ttm", "ps_ttm", "pb_mrq", "pb"}:
        return "multiple"
    return {"cny": "CNY", "pct": "percent", "shares": "shares"}[field.rsplit("_", 1)[-1]]


class _Projection:
    def __init__(self, report: dict[str, Any], digest: str) -> None:
        kind = report.get("kind", "quote")
        if (
            report["stage"] != "FINAL"
            or report["policy_use_authorized"] is not False
            or report["policy"] not in _POLICIES.get(kind, set())
            or sha256_bytes(canonical_json_bytes(report)) != digest
        ):
            raise ValueError("expected the exact verified final research receipt")
        self.report = report
        self.available = _utc(report["decision_time"])
        self.common = {
            "receipt_sha256": digest,
            "kind": kind,
            "policy": report["policy"],
            "status": report["status"],
            "month": report.get("month"),
            "symbol": report.get("symbol"),
            "trade_date": date.fromisoformat(report["trade_date"])
            if report["trade_date"]
            else None,
            "available_at": self.available,
            "policy_use_authorized": False,
        }
        self.rows: dict[str, list[dict[str, Any]]] = {name: [] for name in SCHEMAS}
        self.clocks: dict[str, datetime] = {}
        self.inputs: dict[str, dict[str, str]] = {}
        for sequence, attempt in enumerate(report["attempts"], start=1):
            provider = attempt["provider"]
            start, observed = _utc(attempt["started_at"]), _utc(attempt["observed_at"])
            if not start <= observed <= self.available or provider in self.clocks:
                raise ValueError("invalid observation chronology or duplicate source")
            self.clocks[provider] = observed
            self.add(
                "attempts",
                provider=provider,
                sequence=sequence,
                endpoint=attempt["endpoint"],
                identity_endpoint=report.get("cninfo_identity_endpoint")
                if provider == "cninfo"
                else None,
                started_at=start,
                elapsed_ms=attempt["elapsed_ms"],
                error=attempt["error"],
            )
            if attempt["error"] is None:
                self.inputs[provider] = attempt["values"]
            else:
                self.issue("SOURCE_ERROR", provider=provider, detail=attempt["error"])

    def add(self, table: str, **columns: Any) -> None:
        # Source rows carry their request's observation clock. Review-only diagnoses
        # (e.g. a missing field) first exist when reconciliation finishes.
        source = columns.get("provider")
        observed = self.clocks[source] if source else self.available
        self.rows[table].append({**self.common, "observed_at": observed, **columns})

    def issue(self, issue: str, **columns: Any) -> None:
        self.add("quality", issue=issue, **columns)

    def metric(
        self, symbol: str, field: str, value: str, provider: str, support: list[str]
    ) -> None:
        if provider not in support or not set(support) <= self.inputs.keys():
            raise ValueError("metric lacks successful provider evidence")
        self.add(
            "metrics",
            symbol=symbol,
            board=_board(symbol),
            category=_category(field, provider),
            field=field,
            value=Decimal(value),
            unit=_unit(field),
            provider=provider,
            support=support,
            single_source=len(support) == 1,
        )

    def conflicts(self, symbol: str, conflicts: dict[str, dict[str, str]]) -> None:
        for field, evidence in sorted(conflicts.items()):
            self.issue(
                "CONFLICT",
                symbol=symbol,
                field=field,
                detail=canonical_json_bytes(evidence).decode(),
            )

    def stock(self) -> None:
        report = self.report
        symbol = report["symbol"]
        for field, selected in sorted(report["fields"].items()):
            self.metric(symbol, field, selected["value"], selected["provider"], selected["support"])
        self.conflicts(symbol, report["conflicts"])
        for field in sorted(set(report["withheld"]) - report["conflicts"].keys()):
            self.issue("WITHHELD", field=field)
        for field in sorted(set(report["missing"]) - set(report["withheld"])):
            self.issue("MISSING_FIELD", field=field)
        for disclosure in report.get("disclosures") or ():
            self.add(
                "disclosures",
                provider="cninfo",
                announcement_id=disclosure["id"],
                published_date=date.fromisoformat(disclosure["day"]),
                title=disclosure["title"],
                url=disclosure["url"],
            )

    def month(self) -> None:
        report = self.report
        for provider in ("baostock_calendar", "szse_calendar"):
            for day, flag in sorted(self.inputs.get(provider, {}).items()):
                self.add(
                    "calendar",
                    provider=provider,
                    calendar_date=date.fromisoformat(day),
                    is_open=flag == "1",
                    confirmed=bool(report["trade_date"])
                    and day not in report["calendar_conflicts"],
                )
        for day in report["calendar_conflicts"]:
            self.issue("CALENDAR_CONFLICT", detail=day)
        if not report["trade_date"]:
            if not report["calendar_conflicts"]:
                self.issue("CALENDAR_UNCONFIRMED")
            return
        market = self.inputs.get("baostock_market", {})
        if market.get("is_open") != "1":
            self.issue("MARKET_UNAVAILABLE")
            return

        trading: set[str] = set()
        for symbol, flag in sorted(market.items()):
            if symbol == "is_open":
                continue
            board = _board(symbol)
            if board is None:
                self.issue("EXCLUDED_SECURITY", symbol=symbol, provider="baostock_market")
                continue
            self.add(
                "universe",
                provider="baostock_market",
                symbol=symbol,
                board=board,
                is_trading=flag == "1",
            )
            if flag == "1":
                trading.add(symbol)
        for symbol in report["missing_indicators"]:
            self.issue("MISSING_INDICATOR", symbol=symbol)
        for provider in ("eastmoney_basic", "tushare_basic"):
            if provider in self.inputs:
                symbols = self.inputs[provider].keys()
                for symbol in sorted(symbols - trading):
                    self.issue("EXTRA_INDICATOR", symbol=symbol, provider=provider)
                for symbol in sorted(trading - symbols):
                    self.issue("SOURCE_GAP", symbol=symbol, provider=provider)
        expected = _MONTH_FIELDS | ({"pb", "turnover_pct"} if report["with_tushare"] else set())
        for symbol in sorted(trading):
            values = report["indicators"].get(symbol, {})
            sources = report["indicator_sources"].get(symbol, {})
            corroboration = report["indicator_corroboration"].get(symbol, {})
            conflicts = report["indicator_conflicts"].get(symbol, {})
            self.conflicts(symbol, conflicts)
            for field in sorted(expected - values.keys() - conflicts.keys()):
                self.issue("MISSING_FIELD", symbol=symbol, field=field)
            for field, value in sorted(values.items()):
                provider = sources[field]
                self.metric(symbol, field, value, provider, corroboration.get(field, [provider]))


def project(report: dict[str, Any], receipt_sha256: str) -> dict[str, pa.Table]:
    """Materialize one replayed receipt, retaining typed empty tables for all absent domains.

    Call only after load_review/load_research or equivalent canonical replay. This adapter
    binds the reviewed mapping to its digest and never contacts a data provider.
    """
    projection = _Projection(report, receipt_sha256)
    if report.get("kind") == "month":
        projection.month()
    else:
        projection.stock()
    return {
        key: pa.Table.from_pylist(projection.rows[key], schema=schema)
        for key, schema in SCHEMAS.items()
    }
