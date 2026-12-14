"""Offline, replayable monthly comparisons. Does not publish P3/P5 features."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ashare_decision_engine.features.observed_valuation import ObservedInputs, project_observed
from ashare_decision_engine.features.valuation import POLICY, Observation, score_month
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc,
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
    strict_json_object,
    utc_text,
)
from ashare_decision_engine.storage.annual_review import load_review
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.research_warehouse import (
    ResearchUnavailable,
    describe,
    verified_review_at,
)
from ashare_decision_engine.storage.valuation_inputs import load_annual, load_industries

_FORMAT = "monthly-valuation-research.v1"
_FIELDS = ("pb_mrq", "pe_ttm", "total_market_cap_cny")
_FACTORS = ("bp_mrq", "ep_ttm", "bp", "ep", "cfo_p", "ebit_ev")


class SilverInputs(BaseModel):
    """A fixed scope for this offline comparison, never a free-form join or a live lookup."""

    model_config = ConfigDict(extra="forbid", strict=True)
    fundamentals: ManifestRef
    membership: ManifestRef
    taxonomy_nodes: ManifestRef
    taxonomy: str
    taxonomy_version: str
    level: Annotated[int, Field(gt=0)]
    financial_industry_codes: Annotated[list[str], Field(min_length=1)]

    @field_validator("financial_industry_codes")
    @classmethod
    def _validate_codes(cls, codes: list[str]) -> list[str]:
        if any(not v or v.strip() != v for v in codes) or len(codes) != len(set(codes)):
            raise ValueError("expected unique financial industry codes")
        return sorted(codes)


def _cross_section(
    layout: LakeLayout,
    stocks: list[dict[str, Any]],
    trade_date: date,
    refs: SilverInputs | None,
    attribution: dict[str, dict[str, Any]],
    observed: ObservedInputs | None,
) -> list[dict[str, Any]]:
    symbols = {s["symbol"] for s in stocks}
    annual = (
        load_annual(layout, refs.fundamentals, trade_date=trade_date, symbols=symbols)
        if refs
        else {}
    )
    industries = (
        load_industries(
            layout,
            refs.membership,
            refs.taxonomy_nodes,
            trade_date=trade_date,
            symbols=symbols,
            taxonomy=refs.taxonomy,
            taxonomy_version=refs.taxonomy_version,
            level=refs.level,
            required_codes=frozenset(refs.financial_industry_codes),
        )
        if refs
        else {}
    )
    exclusions = frozenset(refs.financial_industry_codes if refs else [])
    if observed is not None:
        annual, industries = observed.annual, observed.industries
        exclusions = observed.excluded_industries
    observations = []
    for s in stocks:
        symbol = s["symbol"]
        if s["trade_date"] != trade_date:
            raise ValueError("mixed trading dates")
        evidence = attribution[symbol]
        evidence["universe_provider"] = s["universe_provider"]
        amounts = asdict(annual[symbol]) if symbol in annual else {}
        evidence["annual"] = amounts.pop("evidence", None)
        industry = industries.get(symbol)
        evidence["industry"] = industry.evidence if industry else None
        observations.append(
            Observation(
                symbol=symbol,
                industry=industry.code if industry else None,
                market_cap=s["total_market_cap_cny"],
                pb_mrq=s["pb_mrq"],
                pe_ttm=s["pe_ttm"],
                **amounts,
            )
        )
    scored = score_month(
        observations,
        trade_date=trade_date,
        excluded_industries=exclusions,
    )
    return [
        {**row.model_dump(mode="json"), "evidence": attribution[row.observation.symbol]}
        for row in scored
    ]


def build_report(
    layout: LakeLayout,
    *,
    as_of: datetime,
    scope: str | None = None,
    receipt: str | None = None,
    refs: SilverInputs | None = None,
    public_receipt: str | None = None,
) -> dict[str, Any]:
    """Read one verified Gold version and optional, independently pinned Silver inputs."""
    if refs is not None and public_receipt is not None:
        raise ValueError("choose one evidence mode")
    cutoff = aware_utc(as_of, field_name="as_of")
    if cutoff > datetime.now(UTC) or (receipt is None) == (scope is None):
        raise ValueError("require one month or receipt and a historical cutoff")
    entry, tables = verified_review_at(
        layout, as_of=cutoff, receipt=receipt, kind="month" if scope else None, scope=scope
    )
    if entry.kind != "month":
        raise ResearchUnavailable("A monthly research receipt is required.")
    attempts = tables["attempts"].to_pylist()
    day = attempts[0]["trade_date"]
    stocks = [s for s in tables["monthly_values"].to_pylist() if s["board"] == "main"]
    attribution: dict[str, dict[str, Any]] = defaultdict(dict)
    for metric in tables["metrics"].to_pylist():
        if metric["field"] in _FIELDS and metric["board"] == "main":
            attribution[metric["symbol"]][metric["field"]] = {
                k: metric[k] for k in ("provider", "support", "single_source")
            }
    observed = None
    if public_receipt is not None:
        review = load_review(
            layout,
            public_receipt,
            market_receipt=entry.receipt_sha256,
            trade_date=day,
            market_available=entry.decision_time,
            as_of=cutoff,
        )
        observed = project_observed(review, public_receipt, {s["symbol"] for s in stocks})
    rows = (
        _cross_section(layout, stocks, day, refs, attribution, observed) if day and stocks else []
    )
    ranked = sum(row["ranking"] is not None for row in rows)
    return {
        "format": _FORMAT if observed is None else "monthly-valuation-observed.v1",
        **(
            {"public_inputs": observed.metadata, "historical_signal_authorized": False}
            if observed
            else {}
        ),
        "policy": POLICY.model_dump(mode="json"),
        "as_of": utc_text(cutoff),
        "trade_date": day.isoformat() if day else None,
        "market": describe(entry),
        "silver": refs.model_dump(mode="json") if refs else None,
        "sources": [
            {
                "provider": a["provider"],
                "endpoint": a["endpoint"],
                "error": a["error"],
                "observed_at": utc_text(a["observed_at"]),
            }
            for a in attempts
        ],
        "quality_counts": dict(Counter(tables["quality"]["issue"].to_pylist())),
        "coverage": {
            "main_board": len(rows),
            "ranked": ranked,
            **{k: sum(r["factors"][k] is not None for r in rows) for k in _FACTORS},
            "exclusions": dict(Counter(e for r in rows for e in r["exclusions"])),
            "issues": dict(Counter(e for r in rows for e in r["factors"]["issues"])),
        },
        "status": "NO_UNIVERSE" if not rows else "RANKED" if ranked else "NO_RANKING",
        "policy_use_authorized": False,
        "execution_authorized": False,
        "actionable": False,
        "rows": rows,
    }


def archive(layout: LakeLayout, report: dict[str, Any]) -> str:
    payload = canonical_json_bytes(report)
    digest = sha256_bytes(payload)
    publish_immutable_bytes(
        root=resolve_existing_root(layout.root),
        target=layout.reports / "monthly-valuation" / f"{digest}.json",
        payload=payload,
    )
    if "public_inputs" in report:
        from ashare_decision_engine.reporting.observed_valuation import render_observed

        publish_immutable_bytes(
            root=resolve_existing_root(layout.root),
            target=layout.reports / "monthly-valuation" / f"{digest}.csv",
            payload=render_observed(report, digest),
        )
    return digest


def replay(layout: LakeLayout, digest: str) -> dict[str, Any]:
    """Reopen the pinned market and Silver evidence, not the latest edition for a month."""
    require_sha256(digest, field_name="valuation report")
    _, raw = read_regular_file_without_symlinks(
        layout.reports / "monthly-valuation" / f"{digest}.json"
    )
    if sha256_bytes(raw) != digest:
        raise ValueError("damaged valuation report")
    saved: dict[str, Any] = strict_json_object(raw)
    refs = saved["silver"]
    rebuilt = build_report(
        layout,
        as_of=datetime.fromisoformat(saved["as_of"]),
        receipt=saved["market"]["receipt_sha256"],
        refs=SilverInputs.model_validate(refs) if refs is not None else None,
        public_receipt=saved.get("public_inputs", {}).get("receipt_sha256"),
    )
    if canonical_json_bytes(rebuilt) != raw:
        raise ValueError("valuation failed replay")
    if "public_inputs" in rebuilt:
        from ashare_decision_engine.reporting.observed_valuation import render_observed

        _, csv = read_regular_file_without_symlinks(
            layout.reports / "monthly-valuation" / f"{digest}.csv"
        )
        if csv != render_observed(rebuilt, digest):
            raise ValueError("valuation CSV failed replay")
    return rebuilt
