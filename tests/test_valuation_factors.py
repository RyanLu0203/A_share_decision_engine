from datetime import date, timedelta
from decimal import Decimal as D
from decimal import localcontext

import pytest

from ashare_decision_engine.features.valuation import POLICY, Observation, score_month

DAY = date(2025, 4, 30)
FY = date(2024, 12, 31)


def obs(i=1, **updates):
    raw = dict(
        symbol=f"600{i:03}.SH",
        industry="C",
        period_end=FY,
        equity=D(i),
        profit=D(i),
        cfo=D(i),
        market_cap=D(100),
    )
    return Observation.model_validate({**raw, **updates})


def score(*rows, day=DAY):
    return score_month(rows, trade_date=day, excluded_industries=frozenset({"J"}))


def test_negative_signed_yields_zero_debt_and_optional_ev_bridge():
    row = obs(
        profit=D(-2),
        cfo=D(0),
        ebit=D(12),
        interest_bearing_debt=D(25),
        cash_equivalents=D(10),
        preferred_equity=D(0),
        minority_interest=D(5),
        pb_mrq=D(2),
        pe_ttm=D(-10),
    )
    f = score(row)[0].factors
    assert (f.bp, f.ep, f.cfo_p) == (D(".01"), D("-.02"), 0)
    assert (f.bp_mrq, f.ep_ttm) == (D(".5"), D("-.1"))
    assert (f.enterprise_value, f.ebit_ev) == (120, D(".1"))
    assert not f.issues
    for update in (
        {"preferred_equity": None},
        {"cash_equivalents": D(130)},
        {"minority_interest": D(-5)},
    ):
        invalid = score(row.model_copy(update=update))[0].factors
        assert invalid.ebit_ev is None and "EV_INCOMPLETE_OR_NONPOSITIVE" in invalid.issues


def test_equal_population_exact_midrank_tie_break_and_determinism():
    rows = [obs(i, profit=D(12 - i), cfo=D(0)) for i in range(1, 12)]
    with localcontext() as ctx:
        ctx.prec = 3
        a = score(*reversed(rows))
    assert a == score(*rows)
    assert [r.observation.symbol for r in a if r.ranking.bp_selected] == ["600010.SH", "600011.SH"]
    assert [r.observation.symbol for r in a if r.ranking.blend3_selected] == [
        "600001.SH",
        "600002.SH",
    ]
    assert len({r.ranking.blend3 for r in a}) == 1
    assert all(r.ranking.peers == 11 for r in a)
    assert all(r.ranking.cfo_p_percentile == r.ranking.blend3 for r in a)


def test_missing_values_never_change_the_denominator_or_use_multiples():
    valid = [obs(i) for i in range(1, 11)]
    invalid = [
        obs(11, cfo=None),
        obs(12, equity=D(-1), pb_mrq=D(2)),
        obs(13, profit=None, pe_ttm=D(20)),
        obs(14, industry=None),
        obs(15, industry="J"),
        obs(16, industry="K"),
        obs(17, market_cap=D(0)),
    ]
    scored = score(*valid, *invalid)
    assert scored[:10] == score(*valid)
    assert all(r.ranking is None for r in scored[10:])
    assert scored[11].factors.bp is None and scored[12].factors.ep is None
    assert [r.exclusions[0] for r in scored[13:16]] == [
        "MISSING_INDUSTRY",
        "EXCLUDED_INDUSTRY",
        "INSUFFICIENT_PEERS",
    ]
    assert scored[16].factors.cfo_p is None
    assert score(*valid[:-1])[0].ranking is None


def test_stale_missing_and_invalid_periods():
    end = FY + timedelta(days=POLICY.maximum_year_end_age_days)
    assert score(obs(), day=end)[0].factors.bp is not None
    stale = score(obs(), day=end + timedelta(days=1))[0]
    assert "STALE_FY" in stale.factors.issues and stale.factors.bp is None
    empty = Observation(symbol="000001.SZ", pe_ttm=D(0), pb_mrq=D(-1))
    assert score(empty)[0].factors.ep_ttm is None and score(empty)[0].factors.bp_mrq is None
    with pytest.raises(ValueError, match="future"):
        score(obs(period_end=date(2025, 12, 31)))
    with pytest.raises(ValueError, match="duplicate"):
        score(obs(), obs())
    for update in (
        {"period_end": None},
        {"period_end": DAY},
        {"symbol": "688001.SH"},
        {"profit": D("NaN")},
        {"market_cap": 2.5},
    ):
        with pytest.raises(ValueError):
            obs(**update)
