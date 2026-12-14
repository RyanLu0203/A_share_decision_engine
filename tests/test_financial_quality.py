from datetime import date
from decimal import Decimal as D

import pytest

from ashare_decision_engine.features.financial_quality import score_quality

DAY = date(2026, 5, 29)
FIRST = "600000.SH"


def sample(n=10):
    """All peers are tied unless a test changes a specific financial input."""
    rows, parsed = [], {}
    for i in range(n):
        symbol = f"600{i:03}.SH"
        issuer = str(1000 + i)
        rows.append(
            {
                "observation": {
                    "symbol": symbol,
                    "industry": "C31",
                    "period_end": "2025-12-31",
                    "equity": "60",
                    "profit": "8",
                    "cfo": "12",
                },
                "evidence": {
                    "annual": {
                        k: {
                            "issuer": issuer,
                            "status": "DETAIL_ONLY",
                            "disclosed": "2026-03-20",
                            "updated": "2026-03-21",
                        }
                        for k in ("equity", "profit", "cfo")
                    }
                },
                "ranking": None,
            }
        )
        for year in (2023, 2024, 2025):
            meta = {
                "period_end": f"{year}-12-31",
                "issuer": issuer,
                "company_type": "通用",
                "disclosed": f"{year + 1}-03-20",
                "updated": f"{year + 1}-03-21",
            }
            parsed.setdefault(f"quality_balance@{year}", {})[symbol] = {
                **meta,
                "assets": "110" if year == 2025 else "90",
                "liabilities": "40" if year == 2025 else "30",
                "equity": "60" if year == 2025 else "40",
                "total_equity": "70" if year == 2025 else "60",
            }
            parsed.setdefault(f"quality_income@{year}", {})[symbol] = {
                **meta,
                "profit": "8",
                "net_profit": str(year - 2015),
                "revenue": "100",
                "cost": "70",
            }
            parsed.setdefault(f"quality_cash@{year}", {})[symbol] = {**meta, "cfo": "12"}
        parsed.setdefault("quality_indicators@2025", {})[symbol] = {**meta, "roic_pct": "13.5"}
    return rows, parsed


def test_parent_roe_consolidated_cash_metrics_and_population_volatility():
    rows, parsed = sample()
    result = score_quality(rows, parsed, DAY)
    m = result[0]["metrics"]
    assert D(m["roe"]) == D(".16")  # Parent profit / average parent equity.
    assert D(m["accruals"]) == D("-.02")  # (10 - 12) / average assets of 100.
    assert D(m["leverage"]).quantize(D(".000001")) == D(".363636")
    assert D(m["cash_conversion"]) == D("1.2")
    assert float(m["cash_conversion_3y"]) == pytest.approx(36 / 27)
    assert D(m["gross_margin"]) == D(".3")
    assert D(m["roic"]) == D(".135")
    # Three consolidated margins of 8%, 9%, 10%. Use a population divisor of 3.
    assert float(m["margin_volatility"]) == pytest.approx((2 / 30000) ** 0.5)
    assert len(result) == 10
    assert all(r["screen"] == "PASS" and D(r["score"]) == 50 for r in result)


def test_rank_directions_endpoints_and_input_order_independence():
    rows, parsed = sample()
    for i, row in enumerate(rows):
        obs = row["observation"]
        code = obs["symbol"]
        obs.update(profit=str(1 + i), cfo=str(10 + i))
        parsed["quality_income@2025"][code]["profit"] = obs["profit"]
        parsed["quality_cash@2025"][code]["cfo"] = obs["cfo"]
        parsed["quality_balance@2025"][code].update(
            liabilities=str(40 - i), total_equity=str(70 + i)
        )
        for year in (2023, 2024):
            parsed[f"quality_income@{year}"][code]["net_profit"] = str(i + 1)
    result = score_quality(rows, parsed, DAY)
    assert score_quality(rows[::-1], parsed, DAY) == result
    assert [r["symbol"] for r in result] == [r["observation"]["symbol"] for r in rows]
    assert [float(r["score"]) for r in result] == pytest.approx([i * 100 / 9 for i in range(10)])
    assert [r["screen"] for r in result] == ["FAIL"] * 2 + ["PASS"] * 8
    assert D(result[0]["p80"]["accruals"]) == D("-.018")


def test_p80_inclusive_and_tied_midrank_with_three_constant_components():
    rows, parsed = sample(11)
    for i, row in enumerate(rows):
        code = row["observation"]["symbol"]
        parsed["quality_balance@2025"][code].update(
            liabilities=str(30 + i), total_equity=str(80 - i)
        )
    result = score_quality(rows, parsed, DAY)
    # With eleven observations P80 is exactly the ninth observation.
    assert [r["screen"] for r in result] == ["PASS"] * 9 + ["FAIL"] * 2
    assert [D(r["score"]) for r in result] == [D("62.5") - D("2.5") * i for i in range(11)]


@pytest.mark.parametrize("cfo", ["0", "-1"])
def test_nonpositive_operating_cash_flow_fails_even_with_equal_accruals(cfo):
    rows, parsed = sample()
    for row in rows:
        obs = row["observation"]
        obs["cfo"] = parsed["quality_cash@2025"][obs["symbol"]]["cfo"] = cfo
    assert all(r["screen"] == "FAIL" for r in score_quality(rows, parsed, DAY))


@pytest.mark.parametrize("net_profit", ["0", "-2"])
def test_nonpositive_profit_does_not_create_cash_conversion(net_profit):
    rows, parsed = sample()
    parsed["quality_income@2025"][FIRST]["net_profit"] = net_profit
    result = score_quality(rows, parsed, DAY)[0]
    assert result["metrics"]["cash_conversion"] is None
    assert D(result["metrics"]["accruals"]) == (D(net_profit) - 12) / 100


def test_missing_old_margin_blocks_score_without_changing_two_year_screen():
    rows, parsed = sample()
    del parsed["quality_income@2023"][FIRST]
    result = score_quality(rows, parsed, DAY)
    assert result[0]["metrics"]["margin_volatility"] is None
    assert result[0]["metrics"]["cash_conversion_3y"] is None
    assert all(r["score"] is None and r["screen"] == "PASS" for r in result)


def test_p80_uses_each_metrics_own_peers_even_with_only_nine_complete_rows():
    rows, parsed = sample(11)
    parsed["quality_balance@2024"][FIRST]["assets"] = None
    parsed["quality_balance@2025"]["600001.SH"]["liabilities"] = None
    result = score_quality(rows, parsed, DAY)
    assert [r["screen"] for r in result] == ["UNKNOWN", "UNKNOWN"] + ["PASS"] * 9
    assert result[0]["peers"] == {"accruals": 10, "leverage": 10, "score": 9}
    assert all(r["score"] is None for r in result)


def test_missing_diagnostic_roic_does_not_change_ranks():
    rows, parsed = sample()
    del parsed["quality_indicators@2025"]
    result = score_quality(rows, parsed, DAY)
    assert all(r["metrics"]["roic"] is None and D(r["score"]) == 50 for r in result)


@pytest.mark.parametrize("assets", [None, "0", "-5"])
def test_invalid_prior_assets_leave_only_nine_accrual_observations(assets):
    rows, parsed = sample()
    parsed["quality_balance@2024"][FIRST]["assets"] = assets
    result = score_quality(rows, parsed, DAY)
    assert result[0]["metrics"]["accruals"] is None
    assert all(r["score"] is None and r["screen"] == "UNKNOWN" for r in result)


@pytest.mark.parametrize("industry", ["J66", "C32"])
def test_small_industries_never_borrow_peers_or_include_financials(industry):
    rows, parsed = sample()
    rows[0]["observation"]["industry"] = industry
    result = score_quality(rows, parsed, DAY)
    assert result[0]["screen"] == ("EXCLUDED" if industry == "J66" else "UNKNOWN")
    assert all(r["screen"] == "UNKNOWN" for r in result[1:])
    assert all(r["score"] is None for r in result)


@pytest.mark.parametrize(
    ("source", "changes"),
    [
        ("quality_balance@2024", {"issuer": "99999"}),
        ("quality_income@2025", {"disclosed": DAY.isoformat(), "updated": DAY.isoformat()}),
        ("quality_cash@2025", {"updated": "2026-05-30"}),
        ("quality_cash@2025", {"updated": None}),
        ("quality_cash@2025", {"cfo": "120"}),
        ("quality_income@2025", {"profit": "10"}),
        ("quality_balance@2025", {"equity": "61"}),
    ],
)
def test_issuer_date_or_valuation_mismatch_cannot_supply_accruals(source, changes):
    rows, parsed = sample(11)
    parsed[source][FIRST].update(changes)
    first, *others = score_quality(rows, parsed, DAY)
    assert first["metrics"]["accruals"] is None
    assert first["issues"] and first["score"] is None
    assert first["screen"] == "UNKNOWN"
    assert all(r["screen"] == "PASS" and D(r["score"]) == 50 for r in others)


def test_conflicting_valuation_evidence_cannot_be_repaired_by_one_vendor():
    rows, parsed = sample(11)
    rows[0]["observation"]["cfo"] = None
    rows[0]["evidence"]["annual"]["cfo"] = {"status": "CONFLICT", "provider": None}
    first = score_quality(rows, parsed, DAY)[0]
    assert first["metrics"]["accruals"] is None
    assert first["screen"] == "UNKNOWN" and first["score"] is None
    assert first["issues"]


def test_only_dated_valuation_detail_can_supply_a_missing_cash_observation():
    rows, parsed = sample(11)
    del parsed["quality_cash@2025"][FIRST]
    first = score_quality(rows, parsed, DAY)[0]
    assert first["evidence"]["crosschecks"]["cfo"] == "PINNED_DETAIL"
    assert first["screen"] == "PASS"
    rows[0]["evidence"]["annual"]["cfo"].update(status="SUMMARY_ONLY", updated=None)
    first = score_quality(rows, parsed, DAY)[0]
    assert first["metrics"]["cfo"] is None and first["screen"] == "UNKNOWN"


def test_balance_sheet_identity_uses_total_equity_and_one_yuan_tolerance():
    rows, parsed = sample(11)
    balance = parsed["quality_balance@2025"][FIRST]
    balance["total_equity"] = "69"
    assert score_quality(rows, parsed, DAY)[0]["screen"] == "PASS"
    balance["total_equity"] = "68.99"
    first = score_quality(rows, parsed, DAY)[0]
    assert "UNBALANCED.quality_balance@2025" in first["issues"]
    assert first["metrics"]["leverage"] is None and first["screen"] == "UNKNOWN"


def test_unknown_industry_financial_statement_and_profit_cash_divergence():
    rows, parsed = sample(12)
    rows[0]["observation"]["industry"] = None
    parsed["quality_income@2025"]["600001.SH"]["company_type"] = "银行"
    parsed["quality_cash@2024"]["600002.SH"]["cfo"] = "13"
    unknown, bank, divergence, *_ = score_quality(rows, parsed, DAY)
    assert unknown["screen"] == "UNKNOWN" and "MISSING_INDUSTRY" in unknown["issues"]
    assert bank["screen"] == "EXCLUDED"
    assert "PROFIT_UP_CASH_DOWN" in divergence["issues"]
    assert divergence["peers"]["score"] == 10


def test_duplicate_symbol_and_mismatched_fiscal_year_are_rejected():
    rows, parsed = sample()
    with pytest.raises(ValueError, match="duplicate"):
        score_quality([*rows, rows[0]], parsed, DAY)
    rows[0]["observation"]["period_end"] = "2024-12-31"
    with pytest.raises(ValueError, match="period"):
        score_quality(rows, parsed, DAY)
