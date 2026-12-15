"""Join normalized annual observations by issuer, period and pinned valuation evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

type Parsed = dict[str, dict[str, str | None]]
type Amounts = dict[str, Decimal]

COLUMNS = {
    "balance": ("assets", "liabilities", "equity", "total_equity"),
    "income": ("net_profit", "profit", "revenue", "cost"),
    "cash": ("cfo",),
    "indicators": ("roic_pct",),
}
_CROSSCHECK = {"balance": "equity", "income": "profit", "cash": "cfo"}
BALANCE_TOLERANCE_CNY = 1


@dataclass
class Statements:
    years: list[Amounts]
    evidence: dict[str, Any]
    issues: list[str]
    excluded: bool


def reconcile(
    row: dict[str, Any], parsed: dict[str, Parsed], day: date, *, early: bool = False
) -> Statements:
    from ashare_decision_engine.features.fiscal import anchor as fiscal_anchor

    obs = row["observation"]
    symbol = obs["symbol"]
    anchors = row["evidence"]["annual"]
    fy = fiscal_anchor(day, before_filing_deadline=early).year
    period = date(fy, 12, 31).isoformat()
    if obs["period_end"] != period:
        raise ValueError("inconsistent valuation period")
    history = {
        (kind, i): parsed.get(f"quality_{kind}@{fy - i}", {}).get(symbol)
        for i in range(3)
        for kind in COLUMNS
        if not i or kind != "indicators"
    }
    issuers = {item["issuer"] for item in history.values() if item}
    issuers.update(a["issuer"] for a in anchors.values() if a.get("issuer"))
    types = {a["company_type"] for a in history.values() if a and a["company_type"]}
    evidence: dict[str, Any] = {"issuers": sorted(issuers), "crosschecks": {}, "tables": {}}
    result = Statements([{}, {}, {}], evidence, [], False)
    if (
        (obs["industry"] or "").startswith("J")
        or types.intersection({"银行", "保险", "证券"})
        or any(a["status"] == "FINANCIAL_STATEMENT" for a in anchors.values())
    ):
        result.excluded = True
        result.issues.append("FINANCIAL")
        return result
    if len(issuers) > 1 or any(a["status"] == "IDENTITY_CONFLICT" for a in anchors.values()):
        result.issues.append("IDENTITY_CONFLICT")
        return result

    for (kind, offset), record in history.items():
        job = f"quality_{kind}@{fy - offset}"
        values = result.years[offset]
        field = _CROSSCHECK.get(kind) if not offset else None
        if record is not None:
            evidence["tables"][job] = {k: record[k] for k in ("period_end", "disclosed", "updated")}
            if (
                not record["disclosed"]
                or not record["updated"]
                or record["period_end"] != f"{fy - offset}-12-31"
                or not f"{fy - offset}-12-31"
                < record["disclosed"]
                <= record["updated"]
                < day.isoformat()
            ):
                result.issues.append("INVALID_DATE." + job)
                continue
        else:
            result.issues.append("MISSING." + job)

        amounts = {k: Decimal(v) for k in COLUMNS[kind] if record and (v := record[k]) is not None}
        if field:
            anchor = anchors[field]
            old = Decimal(obs[field]) if obs.get(field) is not None else None
            new = amounts.get(field)
            if anchor["status"] in {"CONFLICT", "UNCONFIRMED_DETAIL_DATE"} or (
                new is not None and old is not None and new != old
            ):
                evidence["crosschecks"][field] = "BLOCKED"
                result.issues.append("VALUATION_CONFLICT." + field)
                continue
            if new is not None:
                evidence["crosschecks"][field] = "MATCH" if old is not None else "QUALITY_ONLY"
            elif (
                old is not None
                and anchor.get("issuer")
                and anchor.get("updated")
                and anchor.get("disclosed")
                and period < anchor["disclosed"] <= anchor["updated"] < day.isoformat()
            ):
                # Exactly the same FY detail in the pinned valuation. Never roll a period forward.
                amounts[field] = old
                evidence["crosschecks"][field] = "PINNED_DETAIL"
            else:
                evidence["crosschecks"][field] = "MISSING"

        if kind == "balance" and {"assets", "liabilities", "total_equity"} <= amounts.keys():
            delta = amounts["assets"] - amounts["liabilities"] - amounts["total_equity"]
            if abs(delta) > BALANCE_TOLERANCE_CNY:
                result.issues.append("UNBALANCED." + job)
                continue
        values.update(amounts)
    return result
