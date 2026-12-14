"""Reconcile public observations without promoting them into accepted financial histories."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from ashare_decision_engine.orchestration.annual_review import INDUSTRY, Parsed, Review
from ashare_decision_engine.storage.valuation_inputs import AnnualInputs, IndustryInput

# Weekly observations can predate a session. Don't extend one snapshot across months.
_MAX_INDUSTRY_AGE_DAYS = 7
_FINANCIAL = frozenset({"J66", "J67", "J68", "J69"})
_METRICS = ("equity", "profit", "cfo")


@dataclass(frozen=True, slots=True)
class ObservedInputs:
    annual: dict[str, AnnualInputs]
    industries: dict[str, IndustryInput]
    excluded_industries: frozenset[str]
    metadata: dict[str, Any]


def _field(
    field: str, rows: dict[str, dict[str, str | None]], day: date
) -> tuple[Decimal | None, dict[str, Any]]:
    detail = "eastmoney_fy_" + field
    check = "eastmoney_check_" + field
    primary = rows.get(detail)
    secondary = rows.get(check)
    chosen: dict[str, Any] = {"provider": None, "support": []}
    # Only the detail table exposes an update date. Don't restore a known late revision
    # by falling back to the less specific summary.
    if primary and (
        not primary["updated"]
        or primary["updated"] >= day.isoformat()
        or not primary["disclosed"]
        or primary["disclosed"] >= day.isoformat()
        or primary["updated"] < primary["disclosed"]
    ):
        return None, {**chosen, "status": "UNCONFIRMED_DETAIL_DATE"}
    valid: dict[str, Decimal] = {}
    for key, row in ((detail, primary), (check, secondary)):
        if (
            row
            and row["amount"] is not None
            and row["disclosed"]
            and row["disclosed"] < day.isoformat()
        ):
            valid[key] = Decimal(row["amount"])
    if len(set(valid.values())) > 1:
        return None, {
            **chosen,
            "status": "CONFLICT",
            "amounts": {k: str(v) for k, v in valid.items()},
        }
    if not valid:
        return None, {**chosen, "status": "MISSING"}
    source = detail if detail in valid else check
    return valid[source], {
        "status": "SAME_VENDOR_MATCH"
        if len(valid) > 1
        else "DETAIL_ONLY"
        if source == detail
        else "SUMMARY_ONLY",
        "provider": source,
        "support": sorted(valid),
        "disclosed": rows[source]["disclosed"],
        "updated": rows[source]["updated"],
        "issuer": rows[source]["issuer"],
    }


def _annual(
    symbol: str, review: Review, parsed: dict[str, Parsed], counts: Counter[str]
) -> AnnualInputs:
    rows = {
        key: values[symbol]
        for key, values in parsed.items()
        if key != INDUSTRY and symbol in values
    }
    issuers = {r["issuer"] for r in rows.values()}
    kinds = {r["company_type"] for r in rows.values() if r["company_type"]}
    evidence: dict[str, Any] = {}
    amounts: dict[str, Decimal | None] = {}
    info: dict[str, Any]
    for field in _METRICS:
        if len(issuers) > 1 or len(kinds) > 1:
            value, info = None, {"provider": None, "status": "IDENTITY_CONFLICT"}
        elif kinds and kinds != {"通用"}:
            value, info = None, {"provider": None, "status": "FINANCIAL_STATEMENT"}
        else:
            value, info = _field(field, rows, review.trade_date)
        counts[field + "." + info["status"]] += 1
        amounts[field] = value
        evidence[field] = info
    return AnnualInputs(
        review.period_end, amounts["equity"], amounts["profit"], amounts["cfo"], evidence
    )


def project_observed(review: Review, digest: str, symbols: set[str]) -> ObservedInputs:
    parsed = review.parse()
    counts: Counter[str] = Counter()
    annual = {}
    industries = {}
    excluded = set(_FINANCIAL)
    for symbol in sorted(symbols):
        annual[symbol] = _annual(symbol, review, parsed, counts)
        sector = parsed.get(INDUSTRY, {}).get(symbol)
        if not sector or sector["code"] is None:
            counts["industry.MISSING"] += 1
            continue
        if (
            review.trade_date - date.fromisoformat(sector["update_date"] or "")
        ).days > _MAX_INDUSTRY_AGE_DAYS:
            counts["industry.STALE"] += 1
            continue
        code = sector["code"]
        if code.startswith("J"):
            excluded.add(code)
        counts["industry.OBSERVED"] += 1
        industries[symbol] = IndustryInput(
            code, {"provider": INDUSTRY, "taxonomy": "CSRC", **sector}
        )
    metadata = {
        "policy": review.policy,
        "receipt_sha256": digest,
        "period_end": review.period_end.isoformat(),
        "available_at": review.available_at.isoformat(),
        "started_at": review.started_at.isoformat(),
        "financial_industry_codes": sorted(excluded),
        "max_industry_age_days": _MAX_INDUSTRY_AGE_DAYS,
        "field_counts": dict(counts),
        "historical_signal_authorized": False,
        "independent_statement_verification": False,
        "sources": [
            {**a.model_dump(mode="json", exclude={"values"}), "rows": len(a.values)}
            for a in review.attempts
        ],
    }
    return ObservedInputs(annual, industries, frozenset(excluded), metadata)
