"""Read-only, close-time research projections from pinned Silver histories."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ashare_decision_engine.data.contracts import DatasetName, PITMetadata
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalUnit,
    StatementType,
    fundamental_statement_at,
)
from ashare_decision_engine.data.industry_membership import industry_membership_at
from ashare_decision_engine.storage._decision_snapshot_io import resolve_silver_reference
from ashare_decision_engine.storage.fundamentals import load_fundamental_fact_history
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import (
    load_industry_membership_history,
    load_industry_taxonomy,
)

_ANNUAL_METRICS = {
    StatementType.BALANCE_SHEET: {
        "total_hldr_eqy_exc_min_int": "equity",
        "interest_bearing_debt": "interest_bearing_debt",
        "preferred_equity": "preferred_equity",
        "minority_interest": "minority_interest",
        "cash_equivalents": "cash_equivalents",
    },
    StatementType.INCOME_STATEMENT: {"n_income_attr_p": "profit", "ebit": "ebit"},
    StatementType.CASH_FLOW_STATEMENT: {"n_cashflow_act": "cfo"},
}


@dataclass(frozen=True, slots=True)
class AnnualInputs:
    period_end: date
    equity: Decimal | None
    profit: Decimal | None
    cfo: Decimal | None
    evidence: dict[str, Any]
    ebit: Decimal | None = None
    interest_bearing_debt: Decimal | None = None
    preferred_equity: Decimal | None = None
    minority_interest: Decimal | None = None
    cash_equivalents: Decimal | None = None


@dataclass(frozen=True, slots=True)
class IndustryInput:
    code: str
    evidence: dict[str, Any]


def _path(layout: LakeLayout, ref: ManifestRef, dataset: DatasetName) -> Path:
    if not re.fullmatch(
        rf"dataset={dataset.value}/version=[0-9a-f]{{64}}/manifest\.json", ref.path
    ):
        raise ValueError("expected an exact Silver version for the requested dataset")
    return resolve_silver_reference(layout, ref)


def _close(day: date) -> datetime:
    if type(day) is not date:
        raise ValueError("trade_date must be a date")
    return datetime.combine(day, time(15), ZoneInfo("Asia/Shanghai"))


def _visible(pit: PITMetadata, cutoff: datetime) -> bool:
    return (
        pit.is_available_by(cutoff)
        and pit.event_time <= cutoff
        and pit.observed_at <= pit.ingested_at <= cutoff
        and (pit.source_updated_at is None or pit.source_updated_at <= cutoff)
    )


def _lineage(pit: PITMetadata) -> dict[str, Any]:
    # Source references may include private query strings. Keep opaque identifiers hashed.
    return {
        "provider": pit.provider,
        "run_id": pit.ingestion_run_id,
        "source_record_sha256": sha256(pit.source_record_id.encode()).hexdigest()
        if pit.source_record_id
        else None,
        "revision_sha256": sha256(pit.revision_id.encode()).hexdigest()
        if pit.revision_id
        else None,
        "available_at": pit.available_at.isoformat() if pit.available_at else None,
        "observed_at": pit.observed_at.isoformat(),
        "ingested_at": pit.ingested_at.isoformat(),
    }


def load_annual(
    layout: LakeLayout, reference: ManifestRef, *, trade_date: date, symbols: set[str]
) -> dict[str, AnnualInputs]:
    """Resolve one latest consolidated FY per issuer, even if the new year is incomplete."""
    cutoff = _close(trade_date)
    rows = load_fundamental_fact_history(
        _path(layout, reference, DatasetName.FUNDAMENTAL_PIT),
        expected_manifest_sha256=reference.sha256,
    )
    latest: dict[str, date] = {}
    statements: dict[tuple[str, date, StatementType], list[FundamentalFactRecord]] = defaultdict(
        list
    )
    for row in rows:
        if (
            row.symbol not in symbols
            or row.filing_type != FilingType.FY
            or row.consolidation_scope != ConsolidationScope.CONSOLIDATED
        ):
            continue
        statements[row.symbol, row.period_end, row.statement_type].append(row)
        if row.published_at <= cutoff and row.pit.is_available_by(cutoff):
            latest[row.symbol] = max(row.period_end, latest.get(row.symbol, date.min))
    result: dict[str, AnnualInputs] = {}
    for symbol, period in sorted(latest.items()):
        evidence: dict[str, Any] = {
            "manifest_sha256": reference.sha256,
            "cutoff": cutoff.isoformat(),
        }
        values: dict[str, Decimal] = {}
        for kind, metrics in _ANNUAL_METRICS.items():
            bundle = statements.get((symbol, period, kind), [])
            if not any(r.published_at <= cutoff and r.pit.is_available_by(cutoff) for r in bundle):
                continue
            selected = fundamental_statement_at(
                bundle, cutoff, identity=bundle[0].statement_identity
            )
            # A partially ingested restatement cannot contribute any fact or restore older data.
            if not all(_visible(r.pit, cutoff) for r in selected):
                continue
            for fact in selected:
                name = metrics.get(fact.metric)
                if name is None:
                    continue
                if fact.unit != FundamentalUnit.CURRENCY or fact.currency != "CNY":
                    raise ValueError("annual valuation requires CNY statement totals")
                values[name] = fact.value
                evidence[name] = {
                    **_lineage(fact.pit),
                    "metric": fact.metric,
                    "revision_sequence": fact.revision_sequence,
                    "published_at": fact.published_at.isoformat(),
                }
        if values:
            result[symbol] = AnnualInputs(
                period_end=period,
                equity=values.get("equity"),
                profit=values.get("profit"),
                cfo=values.get("cfo"),
                evidence=evidence,
                ebit=values.get("ebit"),
                interest_bearing_debt=values.get("interest_bearing_debt"),
                preferred_equity=values.get("preferred_equity"),
                minority_interest=values.get("minority_interest"),
                cash_equivalents=values.get("cash_equivalents"),
            )
    return result


def load_industries(
    layout: LakeLayout,
    membership: ManifestRef,
    taxonomy_nodes: ManifestRef,
    *,
    trade_date: date,
    symbols: set[str],
    taxonomy: str,
    taxonomy_version: str,
    level: int,
    required_codes: frozenset[str] = frozenset(),
) -> dict[str, IndustryInput]:
    """Return visible memberships only. Histories and conflicting joins fail as a unit."""
    cutoff = _close(trade_date)
    if (
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", taxonomy)
        or not taxonomy_version.strip()
        or type(level) is not int
        or level < 1
    ):
        raise ValueError("invalid industry scope")
    rows = load_industry_membership_history(
        _path(layout, membership, DatasetName.INDUSTRY_MEMBERSHIP),
        expected_manifest_sha256=membership.sha256,
    )
    nodes = load_industry_taxonomy(
        _path(layout, taxonomy_nodes, DatasetName.INDUSTRY_TAXONOMY),
        expected_manifest_sha256=taxonomy_nodes.sha256,
    )
    scope = (taxonomy, taxonomy_version, level)
    visible_nodes = {
        n.industry_code: n
        for n in nodes
        if (n.taxonomy, n.taxonomy_version, n.level) == scope
        and n.is_effective_on(trade_date)
        and _visible(n.pit, cutoff)
    }
    if not required_codes.issubset(visible_nodes):
        raise ValueError("financial exclusions must be exact, effective, visible industry codes")
    eligible = {
        r.symbol
        for r in rows
        if r.symbol in symbols
        and (r.taxonomy, r.taxonomy_version, r.level) == scope
        and r.is_effective_on(trade_date)
        and r.published_at <= cutoff
        and _visible(r.pit, cutoff)
        and r.industry_code in visible_nodes
    }
    if not eligible:
        return {}
    selected = industry_membership_at(
        rows,
        nodes,
        cutoff,
        taxonomy=taxonomy,
        taxonomy_version=taxonomy_version,
        level=level,
        expected_symbols=sorted(eligible),
    )
    return {
        row.symbol: IndustryInput(
            row.industry_code,
            {
                **_lineage(row.pit),
                "published_at": row.published_at.isoformat(),
                "effective_from": row.effective_from.isoformat(),
                "membership_sha256": membership.sha256,
                "taxonomy_sha256": taxonomy_nodes.sha256,
                "taxonomy": taxonomy,
                "taxonomy_version": taxonomy_version,
                "level": level,
                "node": _lineage(visible_nodes[row.industry_code].pit),
                "cutoff": cutoff.isoformat(),
            },
        )
        for row in selected
    }
