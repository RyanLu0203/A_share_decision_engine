"""Exercise valuation projections against real synthetic Silver manifests."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalUnit,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
)
from ashare_decision_engine.data.industry_membership import IndustryMembershipRecord
from ashare_decision_engine.data.industry_taxonomy import IndustryTaxonomyNode
from ashare_decision_engine.data.quality import DataQualityError
from ashare_decision_engine.storage.fundamentals import publish_fundamental_fact_history
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef
from ashare_decision_engine.storage.reference import (
    publish_industry_membership_history,
    publish_industry_taxonomy,
)
from ashare_decision_engine.storage.silver import PublishedSilverDataset, SilverWriteContext
from ashare_decision_engine.storage.valuation_inputs import (
    IndustryInput,
    load_annual,
    load_industries,
)

CLOSE = datetime(2025, 4, 30, 7, tzinfo=UTC)
LATER = CLOSE + timedelta(microseconds=1)
EARLY = CLOSE - timedelta(days=30)
SYMBOL = "600001.SH"
OTHER = "000001.SZ"
FY = date(2024, 12, 31)
INCOME = StatementType.INCOME_STATEMENT
BALANCE = StatementType.BALANCE_SHEET
CASH = StatementType.CASH_FLOW_STATEMENT
CONTEXT = SilverWriteContext(
    run_ids=("fixture-run",),
    providers=("fixture",),
    request_fingerprints=("fixture-request",),
    source_schema_fingerprints=("fixture-schema",),
    code_commit="fixture-commit",
    config_hash="fixture-config",
    created_at=datetime(2026, 1, 1, tzinfo=UTC),
)


@pytest.fixture
def layout(tmp_path: Path) -> LakeLayout:
    return LakeLayout(tmp_path / "data", tmp_path / "artifacts", tmp_path / "data/state/config")


def _ref(layout: LakeLayout, published: PublishedSilverDataset) -> ManifestRef:
    return ManifestRef(
        path=published.manifest_path.relative_to(layout.silver).as_posix(),
        sha256=published.manifest_sha256,
    )


def _pit(
    day: date, key: str, at: datetime, *, seq: int = 0, observed: datetime | None = None
) -> PITMetadata:
    return PITMetadata(
        event_time=datetime.combine(day, datetime.min.time(), UTC),
        available_at=at,
        observed_at=observed or at,
        ingested_at=observed or at,
        provider="fixture",
        source_record_id=f"sensitive-id-{key}-{seq}",
        revision_id=f"rev-{seq}",
        ingestion_run_id="fixture-run",
    )


def _fact(
    kind: StatementType,
    metric: str,
    *,
    period: date = FY,
    at: datetime = EARLY,
    seq: int = 0,
    value: str = "15",
    observed: datetime | None = None,
    unit: FundamentalUnit = FundamentalUnit.CURRENCY,
) -> FundamentalFactRecord:
    return FundamentalFactRecord(
        symbol=SYMBOL,
        statement_type=kind,
        consolidation_scope=ConsolidationScope.CONSOLIDATED,
        filing_type=FilingType.FY,
        period_basis=PeriodBasis.INSTANT if kind == BALANCE else PeriodBasis.YEAR_TO_DATE,
        period_start=period if kind == BALANCE else date(period.year, 1, 1),
        period_end=period,
        metric=metric,
        value=Decimal(value),
        unit=unit,
        currency="CNY",
        source_company_type="1",
        revision_id=f"rev-{seq}",
        revision_sequence=seq,
        revision_status=RevisionStatus.RESTATED if seq else RevisionStatus.ORIGINAL,
        published_at=at,
        publication_time_basis=PublicationTimeBasis.SOURCE_TIMESTAMP,
        source_document_reference=f"private://do-not-emit/{period}/{kind}/{seq}",
        evidence_kind="full_statement_snapshot",
        pit=_pit(period, metric, at, seq=seq, observed=observed),
    )


def _facts(layout: LakeLayout, *rows: FundamentalFactRecord) -> ManifestRef:
    return _ref(
        layout, publish_fundamental_fact_history(layout=layout, records=rows, context=CONTEXT)
    )


def test_close_atomic_revision_same_fy_and_consolidated_only(layout: LakeLayout) -> None:
    ref = _facts(
        layout,
        _fact(BALANCE, "total_hldr_eqy_exc_min_int", period=date(2023, 12, 31)),
        _fact(INCOME, "n_income_attr_p", value="-1"),
        _fact(INCOME, "net_profit", seq=1, at=CLOSE),
        _fact(INCOME, "n_income_attr_p", seq=2, at=LATER),
        _fact(CASH, "n_cashflow_act", at=CLOSE, value="-12.5"),
        _fact(BALANCE, "total_hldr_eqy_exc_min_int", at=LATER),
        _fact(BALANCE, "total_hldr_eqy_exc_min_int").model_copy(
            update={"consolidation_scope": ConsolidationScope.PARENT_COMPANY}
        ),
    )
    result = load_annual(layout, ref, trade_date=CLOSE.date(), symbols={SYMBOL, OTHER})
    assert set(result) == {SYMBOL}
    item = result[SYMBOL]
    assert item.period_end == FY and item.equity is None and item.profit is None
    assert item.cfo == Decimal("-12.50")
    assert item.evidence["cfo"]["provider"] == "fixture"
    assert item.evidence["manifest_sha256"] == ref.sha256
    assert "private:" not in json.dumps(item.evidence) and "sensitive-id" not in json.dumps(
        item.evidence
    )
    newer = load_annual(layout, ref, trade_date=date(2025, 5, 6), symbols={SYMBOL})[SYMBOL]
    assert newer.equity == newer.profit == Decimal("15")
    assert newer.evidence["profit"]["revision_sequence"] == 2
    assert not load_annual(layout, ref, trade_date=date(2025, 2, 28), symbols={SYMBOL})


def test_exact_ev_components_and_no_approximations(layout: LakeLayout) -> None:
    ref = _facts(
        layout,
        _fact(BALANCE, "total_hldr_eqy_exc_min_int"),
        _fact(BALANCE, "total_liab"),
        _fact(BALANCE, "money_cap"),
        _fact(INCOME, "operate_profit"),
        _fact(BALANCE, "interest_bearing_debt", seq=1, at=CLOSE),
        _fact(BALANCE, "minority_interest", seq=1, at=CLOSE, value="1"),
        _fact(BALANCE, "preferred_equity", seq=1, at=CLOSE, value="0"),
        _fact(BALANCE, "cash_equivalents", seq=1, at=CLOSE, value="3"),
        _fact(INCOME, "ebit", seq=1, at=CLOSE, value="-8"),
    )
    before = load_annual(layout, ref, trade_date=date(2025, 4, 29), symbols={SYMBOL})[SYMBOL]
    assert before.equity == Decimal("15")
    assert before.cash_equivalents is before.interest_bearing_debt is before.ebit is None
    item = load_annual(layout, ref, trade_date=CLOSE.date(), symbols={SYMBOL})[SYMBOL]
    assert item.ebit == Decimal("-8") and item.equity is None
    assert item.interest_bearing_debt == Decimal("15") and item.preferred_equity == 0
    assert item.cash_equivalents == 3 and item.minority_interest == 1


def test_partially_observed_revision_is_not_spliced(layout: LakeLayout) -> None:
    ref = _facts(
        layout,
        _fact(INCOME, "n_income_attr_p"),
        _fact(INCOME, "n_income_attr_p", seq=1, at=CLOSE),
        _fact(INCOME, "revenue", seq=1, at=CLOSE, observed=LATER),
    )
    assert not load_annual(layout, ref, trade_date=CLOSE.date(), symbols={SYMBOL})


def test_wrong_units_and_untrusted_references_fail(layout: LakeLayout) -> None:
    ref = _facts(layout, _fact(INCOME, "n_income_attr_p", unit=FundamentalUnit.CURRENCY_PER_SHARE))
    with pytest.raises(ValueError, match="CNY statement totals"):
        load_annual(layout, ref, trade_date=CLOSE.date(), symbols={SYMBOL})
    for bad in (
        ManifestRef(path="other/manifest.json", sha256=ref.sha256),
        ManifestRef(path=ref.path, sha256="0" * 64),
    ):
        with pytest.raises(ValueError):
            load_annual(layout, bad, trade_date=CLOSE.date(), symbols={SYMBOL})


def _industries(
    layout: LakeLayout, *, conflict: bool = False, node_time: datetime = EARLY
) -> tuple[ManifestRef, ManifestRef]:
    start = date(2025, 1, 1)
    node = IndustryTaxonomyNode(
        taxonomy="CITIC",
        taxonomy_version="2025",
        level=1,
        industry_code="10",
        industry_name="industry",
        effective_from=start,
        pit=_pit(start, "node", node_time),
    )
    rows = [
        IndustryMembershipRecord(
            symbol=symbol,
            taxonomy=node.taxonomy,
            taxonomy_version=node.taxonomy_version,
            level=1,
            industry_code=node.industry_code,
            industry_name="wrong" if conflict else node.industry_name,
            effective_from=start,
            effective_to=end,
            published_at=at,
            source_document_reference="private://do-not-emit",
            evidence_kind="historical_effective_interval",
            pit=_pit(start, symbol, at),
        )
        for symbol, at, end in (
            (SYMBOL, CLOSE, None),
            (OTHER, LATER, None),
            ("600002.SH", EARLY, CLOSE.date()),
        )
    ]
    return (
        _ref(
            layout,
            publish_industry_membership_history(layout=layout, records=rows, context=CONTEXT),
        ),
        _ref(layout, publish_industry_taxonomy(layout=layout, nodes=(node,), context=CONTEXT)),
    )


def _read(layout: LakeLayout, refs: tuple[ManifestRef, ManifestRef]) -> dict[str, IndustryInput]:
    return load_industries(
        layout,
        *refs,
        trade_date=CLOSE.date(),
        symbols={SYMBOL, OTHER, "600002.SH", "000002.SZ"},
        taxonomy="CITIC",
        taxonomy_version="2025",
        level=1,
    )


def test_industries_half_open_and_no_future_or_uncovered_symbols(layout: LakeLayout) -> None:
    refs = _industries(layout)
    result = _read(layout, refs)
    assert set(result) == {SYMBOL}
    assert result[SYMBOL].code == "10"
    evidence = result[SYMBOL].evidence
    assert evidence["membership_sha256"] == refs[0].sha256
    assert evidence["node"]["provider"] == "fixture"
    assert "private:" not in json.dumps(evidence)
    with pytest.raises(ValueError):
        _read(layout, (refs[1], refs[0]))


def test_industries_unavailable_node_is_missing(layout: LakeLayout) -> None:
    assert not _read(layout, _industries(layout, node_time=LATER))


def test_industries_conflict_rejects_projection(layout: LakeLayout) -> None:
    with pytest.raises(DataQualityError, match="TAXONOMY_NODE_NAME_MISMATCH"):
        _read(layout, _industries(layout, conflict=True))


def test_rejects_ambiguous_trade_clock_or_industry_level(layout: LakeLayout) -> None:
    refs = _industries(layout)
    with pytest.raises(ValueError, match="date"):
        load_annual(layout, refs[0], trade_date=CLOSE, symbols={SYMBOL})
    with pytest.raises(ValueError, match="scope"):
        load_industries(
            layout,
            *refs,
            trade_date=CLOSE.date(),
            symbols={SYMBOL},
            taxonomy="CITIC",
            taxonomy_version="2025",
            level=True,
        )
    assert (
        load_industries(
            layout,
            *refs,
            trade_date=CLOSE.date(),
            symbols={SYMBOL},
            taxonomy="CITIC",
            taxonomy_version="2019",
            level=1,
        )
        == {}
    )
