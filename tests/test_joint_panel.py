"""Evidence-clock and model-increment controls for the offline archive adapter."""

import json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from runpy import run_path

import pytest


@pytest.fixture
def api(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(root))
    return run_path(str(root / "joint_panel.py")), run_path(str(root / "joint_backtest.py"))


def observation():
    dates = {}
    for field in ("cfo", "assets", "liabilities", "prior_assets", "net_income"):
        year = 2019 - int(field == "prior_assets")
        dates[field] = dict(
            fiscal_year=year,
            publication=f"{year + 1}-04-20",
            first_usable_close=f"{year + 1}-04-21",
            kind="vendor_dated_original_candidate",
        )
    return dict(
        code="600000",
        tape="600000",
        day=date(2020, 6, 30),
        fy=2019,
        profit_publication=None,
        pub_profit=date(2020, 4, 20),
        first_profit=date(2020, 4, 21),
        bp_grade="proxy",
        book="25",
        price="5",
        ordinary_shares="10",
        bp=".5",
        ordinary_profit="5",
        ep=".10",
        leverage=".3",
        accruals=".1",
        cfo="3",
        industry="C31",
        clocks=json.dumps(dates),
    )


def test_as_of_does_not_select_late_revisions_or_negative_offsets(api):
    panel, _ = api
    r = observation()
    keys = {
        ("600000", 2019): [
            (date(2020, 4, 21), {"profit": Decimal(5)}),
            (date(2020, 7, 2), {"profit": Decimal(6)}),
        ]
    }
    assert panel["_annual"](keys, "600000", 2019, date(2020, 4, 19)) == (None, {})
    row = panel["_convert"](r, keys, Counter())
    assert row.years[0]["profit"] == 5 and row.cfo == 3 and row.accruals == Decimal(".1")
    assert row.years[1:] == ({}, {})


@pytest.mark.parametrize(
    "field,bad",
    [
        ("cfo", {"fiscal_year": 2018}),
        ("cfo", {"first_usable_close": "2020-07-01"}),
        ("net_income", {"publication": "2019-01-01"}),
        ("prior_assets", {"kind": "correction_before"}),
    ],
)
def test_quality_components_require_each_correct_year_and_date(api, field, bad):
    panel, _ = api
    r = observation()
    clocks = json.loads(r["clocks"])
    clocks[field].update(bad)
    r["clocks"] = json.dumps(clocks)
    result = panel["_convert"](r, {}, Counter())
    assert result.accruals is None and result.leverage == Decimal(".3")
    assert (result.cfo is None) == (field == "cfo")
    old = panel["_convert"](r, {}, Counter(), archive_control=True)
    assert (old.accruals is not None) == (bad.get("kind") == "correction_before")


@pytest.mark.parametrize(
    "change", [{"tape": "600001"}, {"first_profit": date(2020, 7, 1)}, {"bp": ".9"}]
)
def test_mixed_identity_future_or_incompatible_price_is_rejected(api, change):
    panel, _ = api
    with pytest.raises(ValueError):
        panel["_convert"]({**observation(), **change}, {}, Counter())


def test_concentration_and_held_event_checks(api):
    _, main = api
    x = dict(months=["a", "b", "c", "d"], monthly_returns=[0.1, 0.1, 0.1, -0.1])
    y = dict(months=x["months"], monthly_returns=[0] * 4)
    s = main["_relative_wealth"](x, y)
    assert s["relative_wealth"] == pytest.approx(1.1**3 * 0.9 - 1)
    assert s["without_top_3"] == pytest.approx(-0.1)
    ex = date(2020, 5, 20)
    rec = date(2020, 5, 19)
    notes = [
        "ACTION_RATIO_MISMATCH CA 600000 ex=2020-05-20",
        "MISSING_EX_DATE 600001 record=2020-05-19",
    ]
    held = main["_action_exposure"](
        notes,
        {ex: [("600000", rec, ex, None, 1.0, 0.0)]},
        [rec, ex],
        [{"day": rec.isoformat(), "holdings": {"600000": 100}}],
    )
    assert held == [notes[0]]
