"""Fiscal arithmetic, evidence clocks and equal opportunity sets for EV comparisons."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from ashare_decision_engine.data.providers import (
    annual_statements as annual,
)
from ashare_decision_engine.data.providers import (
    enterprise_statements as vendor,
)
from ashare_decision_engine.features.diagnosis_enterprise import bridge, panel
from ashare_decision_engine.orchestration import diagnosis_enterprise as evidence
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_public_research import SYMBOL, obs
from test_public_research import layout as layout

PERIOD = date(2023, 12, 31)
DAY = date(2024, 8, 1)
STOCK = dict(id=SYMBOL, industry="C39", annual=[dict(year=2023, assets=10000, net_profit=500)])
CURRENT = dict(cap=4000)
BASE = dict(org="101234", type="通用", published="2024-04-01", updated="2024-04-03")


def source():
    return dict(
        balance=dict(
            **BASE,
            assets="10000",
            shares="100",
            short="700",
            long="200",
            lease="100",
            bonds=None,
            shortBonds=None,
            due=None,
            equity="3000",
            parent="2900",
            minority="100",
            instruments="50",
            preferred="50",
            perpetual=None,
            money="950",
        ),
        income=dict(
            **BASE,
            revenue="5000",
            profit="500",
            pretax="600",
            interestCost="130",
            interestIncome="30",
            recurring="300",
            attributable="400",
        ),
        cash=dict(
            **BASE,
            cash="650",
            fixed="100",
            altFixed="100",
            intangible="20",
            deferred="10",
            rightUse="70",
            cfo="800",
            capex="100",
            cashProfit="500",
        ),
        check=dict(**BASE, debtPct="10", perEbit="7", roicPct="4"),
    )


def test_enterprise_bridge_avoids_duplicate_da_and_counts_senior_claims_once():
    result = bridge(STOCK, CURRENT, source(), PERIOD, DAY)
    assert result["ev"] == 4500 and result["ebit"] == 700 and result["da"] == 200
    assert result["multiple"] == 5 and result["sensitivity"] == pytest.approx(4630 / 900)
    assert result["freeCash"] == 700 and result["cashYield"] == 17.5
    assert result["recurringPct"] == 75 and result["state"] == "OBSERVED_PROXY"
    assert result["otherClaims"] == 50
    assert (
        bridge({**STOCK, "industry": "J66"}, CURRENT, source(), PERIOD, DAY)["state"] == "EXCLUDED"
    )
    assert bridge(STOCK, CURRENT, {}, PERIOD, DAY)["state"] == "MISSING"
    assert bridge(STOCK, CURRENT, source(), PERIOD, date(2024, 4, 2))["issues"] == [
        "DATE_UNAVAILABLE"
    ]


@pytest.mark.parametrize(
    ("part", "key", "bad", "issue"),
    [
        ("check", "org", "001", "ISSUER_CONFLICT"),
        ("balance", "minority", "9", "MINORITY_CONFLICT"),
        ("balance", "lease", None, "DEBT_CONFLICT"),
        ("balance", "preferred", "150", "EQUITY_CLAIM_CONFLICT"),
        ("cash", "fixed", "180", "DEPRECIATION_CONFLICT"),
        ("cash", "intangible", None, "MISSING_DA"),
        ("cash", "cashProfit", "100", "EARNINGS_CONFLICT"),
        ("check", "perEbit", "6", "EBIT_CONFLICT"),
        ("income", "interestCost", None, "MISSING_INTEREST"),
        ("income", "profit", "300", "BASE_CONFLICT"),
        ("cash", "cash", None, "NO_CASH"),
    ],
)
def test_broken_bridges_never_emit_investable_multiples(part, key, bad, issue):
    parts = source()
    parts[part][key] = bad
    result = bridge(STOCK, CURRENT, parts, PERIOD, DAY)
    assert issue in result["issues"] and result["state"] == "HELD" and not result.get("multiple")


def test_same_period_peers_exclude_self_and_disputed_companies():
    stocks = [{**STOCK, "id": str(n)} for n in range(6)]
    tables = {k: {s["id"]: v for s in stocks} for k, v in source().items()}
    markets = {str(n): dict(cap=4000 + n * 900) for n in range(6)}
    result = panel(stocks, markets, tables, PERIOD, DAY)
    assert result["peerCoverage"] == 6 and result["rows"]["0"]["peerMedian"] == 8
    assert result["rows"]["0"]["cheaperPct"] == 100
    assert result["rows"]["5"]["cheaperPct"] == 0
    markets["1"]["cap"] = None
    assert panel(stocks, markets, tables, PERIOD, DAY)["peerCoverage"] == 0


def test_pinned_annual_evidence_offline_resume_and_tamper(layout, monkeypatch):
    layout.reports.mkdir(parents=True)

    def first(jobs, *a, **kw):
        for job in jobs:
            yield (
                obs(job, {SYMBOL: annual._dump(source()[job])})
                if job != "check"
                else obs(job, error="TIMEOUT")
            )

    monkeypatch.setattr(evidence, "race_quotes", first)
    data = dict(
        period=PERIOD.isoformat(),
        sample=False,
        stocks=[STOCK],
        center=dict(market=dict(day=DAY.isoformat()), rows={SYMBOL: CURRENT}),
    )
    assert evidence.current(layout.reports, data, False, pytest.fail) is None
    one = evidence.collect(layout.reports, PERIOD)
    assert evidence.load(layout.reports, data, one)["counts"] == {"MISSING": 1}

    def retry(jobs, *a, **kw):
        assert jobs == ("check",)
        yield obs("check", {SYMBOL: annual._dump(source()["check"])})

    monkeypatch.setattr(evidence, "race_quotes", retry)
    two = evidence.current(layout.reports, data, True, lambda x: None)
    assert two["rows"][SYMBOL]["multiple"] == 5 and not two["policy_use_authorized"]
    assert evidence.current(layout.reports, data, False, pytest.fail) == two
    assert evidence.collect(layout.reports, PERIOD, previous=two["sha"]) == two["sha"]
    row = read_report(layout.reports, evidence.GROUP, two["sha"])
    row["sources"][0]["rows"] += 1
    bad = save_receipt(layout.reports, evidence.GROUP, row)
    with pytest.raises(ValueError):
        evidence.book(layout.reports, bad.stem, PERIOD)


def test_provider_selects_fields_and_rejects_another_period(monkeypatch):
    row = dict(
        SECUCODE=SYMBOL,
        SECURITY_CODE=SYMBOL[:6],
        SECURITY_TYPE_CODE="058001001",
        REPORT_DATE="2023-12-31 00:00:00",
        NOTICE_DATE="2024-04-01 00:00:00",
        ORG_CODE="101234",
        ORG_TYPE="通用",
        CURRENCY="CNY",
        UPDATE_DATE="2024-04-03 00:00:00",
        REPORT_TYPE="年报",
        PER_EBIT=7,
        INTEREST_DEBT_RATIO=10,
        ROIC=4,
    )
    monkeypatch.setattr(annual, "_page", lambda *a, **k: (1, [row]))
    assert vendor.fetch("check", "", PERIOD) == {SYMBOL: annual._dump(source()["check"])}
    row["REPORT_DATE"] = "2022-12-31 00:00:00"
    with pytest.raises(ValueError):
        vendor.fetch("check", "", PERIOD)


def test_matched_value_portfolios_use_the_same_eligible_industry(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from diagnosis_enterprise_plans import match

    group = [
        dict(
            code=str(i),
            blend=6 - i,
            screen="PASS" if i else "FAIL",
            issuer=None,
            **{"yield": i / 100},
        )
        for i in range(6)
    ]
    choices = match(group)
    assert choices == dict(MATCH="1", EV="5", HYBRID="1")
    assert not match(group, issuer=True)
    assert not match(group[:4])
    assert match(group[::-1]) == choices
