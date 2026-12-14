"""Clock separation, selection and reproducibility for the historical regime study."""

from pathlib import Path
from runpy import run_path

import pytest

from ashare_decision_engine.backtest.regime import NAMES
from ashare_decision_engine.backtest.regime_selection import select
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes


@pytest.fixture
def study(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    return run_path(str(scripts / "regime_study.py"))


def test_only_main_first_period_candidates_can_qualify():
    runs = [
        dict(
            mode="primary",
            rule=k,
            slots=n,
            cost=1,
            first=dict(max_drawdown=-0.3, annualized_return=0.15),
            first_events=dict(mean_excess_v1=0.0),
        )
        for k in NAMES
        for n in (5, 8)
    ]
    assert select(runs) == []
    for r in runs:
        if r["rule"] == "C":
            continue
        r["first"].update(max_drawdown=-0.2, annualized_return=0.13)
        r["first_events"]["mean_excess_v1"] = 0.1
        if r["slots"] == 8:
            if r["rule"] == "R0":
                r["first_events"]["mean_excess_v1"] = 0.0
            if r["rule"] == "R1":
                r["first"]["annualized_return"] = 0.129
            if r["rule"] == "R2":
                r["first"]["max_drawdown"] = -0.3
            if r["rule"] == "R3":
                r["first_events"]["mean_excess_v1"] = 0.01
        r["second"] = {"annualized_return": -1}
    extra = [dict(r, cost=2, first={}) for r in runs] + [
        dict(r, mode="fast_3", first={}) for r in runs
    ]
    assert select(list(reversed(runs)) + extra) == ["R4", "R5", "R3"]


def test_period_drops_open_and_crossing_windows(study):
    period = study["_period"]
    windows = [
        dict(complete=True, cut_day="2019-03-01", restore_day="2019-04-01", excess_v1=0.05),
        dict(complete=True, cut_day="2019-04-08", restore_day="2019-05-06", excess_v1=0.8),
        dict(complete=True, cut_day="2019-05-07", restore_day="2019-05-30", excess_v1=-0.1),
        dict(complete=False, cut_day="2019-05-31", restore_day=None, excess_v1=0.9),
    ]
    assert period(windows, True) == dict(completed=1, mean_excess_v1=0.05)
    assert period(windows, False) == dict(completed=1, mean_excess_v1=-0.1)
    assert period(windows[1:], True)["mean_excess_v1"] is None


def test_v1_input_requires_original_digests_and_scope(study, tmp_path):
    from regime_inputs import _reference

    from ashare_decision_engine.backtest.timing import VERSION

    data = b"mode,rule,slots,cost\n"
    body = canonical_json_bytes(
        dict(
            version=VERSION,
            development_only=True,
            execution_authorized=False,
            as_of="2024-03-29T15:00:00+08:00",
            files={"daily.csv": sha256_bytes(data)},
        )
    )
    location = tmp_path / sha256_bytes(body)
    location.mkdir()
    (location / "manifest.json").write_bytes(body)
    (location / "daily.csv").write_bytes(data)
    with pytest.raises(ValueError, match="incomplete"):
        _reference(location)
    (location / "daily.csv").write_bytes(data + b" ")
    with pytest.raises(ValueError, match="daily ledger"):
        _reference(location)
    (location / "manifest.json").write_bytes(body + b" ")
    with pytest.raises(ValueError, match="manifest"):
        _reference(location)


def test_all_readd_count_includes_retries_but_not_anchor_clear_or_incomplete_followup(study):
    from datetime import date, timedelta

    def ledger(targets):
        rows = []
        for i, target in enumerate(targets):
            s = date(2018, 1, 2) + timedelta(days=i)
            rows.append(
                dict(
                    day=str(s + timedelta(days=1)),
                    signal_day=str(s),
                    nav=100.0,
                    buy_cny=0.0,
                    budget=target,
                    from_budget=targets[i - 1] if i else 1.0,
                    weak=i < 13,
                )
            )
        return rows

    cache = {("C", 5, 1): ledger([1] * 14), ("V1", 5, 1): ledger([0.5] * 13 + [1])}
    daily = ledger([0.5, 0.75, 0.5, 1, 0.5] + [0.75] * 8 + [1])
    run = dict(slots=5, cost=1)
    events = study["_diagnose"](run, daily, cache)
    assert len(events) == 1 and events[0]["lead_sessions"] == 12
    assert run["events"]["adds_above_half"] == 3
    assert run["events"]["adds_observed"] == run["events"]["recut_all_10"] == 2
    assert run["events"]["early_buy_count"] == 0
    assert run["budget_days"] == {"0": 0, "25": 0, "50": 3, "75": 9, "100": 2}
