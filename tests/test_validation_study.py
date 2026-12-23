"""Independent checks for paired calendar resampling and the fixed development boundary."""

from __future__ import annotations

import importlib
from pathlib import Path
from random import Random

import pytest

from ashare_decision_engine.reporting import validation_development as dev


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("validation_windows")


def naive(moves):
    nav = peak = trough = 1.0
    dd = 0
    for move in moves:
        nav *= 1 + move
        peak = max(peak, nav)
        trough = min(trough, nav)
        dd = min(dd, nav / peak - 1)
    return nav, peak, trough, dd, len(moves)


def test_bootstrap_preserves_daily_extrema_and_wraps_in_lockstep(modules):
    w = modules
    rng = Random(1138)
    days = [[rng.uniform(-0.05, 0.06) for _ in range(13 + i)] for i in range(7)]
    segments = [naive(batch) for batch in days]
    a = w.merge(segments)
    assert a == pytest.approx(naive([v for batch in days for v in batch]))
    b = w.merge([w.merge(segments[:5]), w.merge(segments[5:])])
    assert a == pytest.approx(b)
    sampled = w.distributions(segments, 3)
    assert len(sampled) == 5000
    for (annual, dd), seq in zip(sampled[:60], w.samples(7, 3)[:60], strict=True):
        wrapped = [(i + j) % 7 for i in seq for j in range(3)][:7]
        nav, _, _, decline, n = naive([v for k in wrapped for v in days[k]])
        assert (annual, dd) == pytest.approx((nav ** (252 / n) - 1, decline))
    same = w.paired(sampled, w.distributions(segments, 3))
    assert same["higher"] == same["shallower"] == same["both"] == 0
    assert same["annualLow"] == same["ddHigh"] == 0
    with pytest.raises(ValueError, match="length"):
        w.samples(2, 3)
    with pytest.raises(ValueError, match="matched"):
        w.paired(sampled[:10], sampled)


def test_development_cannot_pull_future_results_and_adjustment_is_joint(
    modules, tmp_path, monkeypatch
):
    pytest.importorskip("duckdb")
    script = importlib.import_module("validation_study")
    with pytest.raises(ValueError, match="cut-off"):
        script.run(tmp_path / "never-opened", "0" * 64, "2024-04-01T15:00:00+08:00")
    pairs = [{"p": p} for p in (0.4, 0.04, None, 0.01)]
    script._adjust(pairs)
    assert [r["holm_p"] for r in pairs] == [0.8, 0.12, None, 0.04]
    prior = [dict(signal_day="2019-01-01", nav="1", reason="")]
    now = [dict(signal_day="2019-01-01", nav=1, reason=None)]
    assert script._same(now, prior, "book") == 1
    with pytest.raises(ValueError, match="differs"):
        script._same([now[0] | dict(nav=2)], prior, "book")
    monkeypatch.setattr(script, "REPORTS", tmp_path)
    tables = {"test": [{"num": 1}, {"num": 2, "more": "verified"}]}
    seed = script.save({}, tables)
    assert script.save({}, tables, seed.name) == seed
    with pytest.raises(ValueError, match="replay"):
        script.save({}, {"test": [{"num": 0}]}, seed.name)
    with pytest.raises(ValueError, match="empty"):
        script.save({}, {"test": []})


def test_untrusted_archive_and_invalid_set_are_rejected(tmp_path):
    for payload in ({"excess": "NaN"}, {"better_both": "0"}):
        with pytest.raises(ValueError):
            dev._parse(payload)
    assert dev._parse({"return": "1e-3", "better_both": "False", "rule": "C", "mark": ""}) == dict(
        rule="C", mark=None, better_both=False, **{"return": 0.001}
    )
    with pytest.raises(ValueError, match="arms"):
        dev.reconcile({"summary": []})
    sha = "1" * 64
    folder = tmp_path / dev.GROUP / sha
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        dev.load(tmp_path, sha, "0" * 64)


def test_all_legs_must_share_the_calendar_actual_benchmark_and_adjusted_statistics():
    from itertools import product

    fixture = dict(
        summary=[], monthly=[], pairs=[], windows=[], bootstrap=[], sessions=2413, end="2024-03-29"
    )
    for name, extra, slots, cost in product(
        ("C", "R6"), ("", "_TECH", "_ENTER", "_EXIT", "_TREND", "_VOLUME", "_ZONES"), (5, 8), (1, 2)
    ):
        leg = dict(rule=name + extra, slots=slots, cost=cost)
        fixture["summary"].append(
            dict(
                **leg,
                days=2413,
                last_day=fixture["end"],
                final_nav=dev.CAPITAL,
                annualized_return=0.0,
                max_drawdown=0.0,
            )
        )
        for i in range(119):
            year, m = divmod(4 + i, 12)
            date = f"{2014 + year}-{m + 1:02d}"
            fixture["monthly"].append(
                dict(
                    **leg,
                    month=date,
                    days=20 + int(i < 33),
                    start=date + "-01",
                    through=(fixture["end"] if i == 118 else date + "-25"),
                    initial=dev.CAPITAL,
                    nav=dev.CAPITAL,
                    net=0.0,
                    drawdown=0.0,
                    inception_dd=0.0,
                )
            )
        if leg["rule"] == "C":
            continue
        pair = dict(**leg, vs=name if extra else "C")
        fixture["pairs"].append(
            dict(
                **pair,
                months=119,
                annual_delta=0.0,
                dd_relief=0.0,
                better_both=False,
                p=0.7,
                holm_p=1.0,
            )
        )
        for length in [36, 60]:
            fixture["windows"].append(
                dict(**pair, length=length, count=120 - length, higher=0, shallower=0, both=0)
            )
        for length in [3, 6, 12]:
            fixture["bootstrap"].append(
                dict(**pair, block=length, draws=5000, higher=0, shallower=0, both=0)
            )
    dev.reconcile(fixture)
    for tab, field, value in [
        ("monthly", "through", "2024-04-20"),
        ("summary", "annualized_return", 0.05),
        ("pairs", "holm_p", 0),
        ("pairs", "better_both", True),
        ("bootstrap", "vs", "unrelated"),
        ("windows", "both", 30),
    ]:
        row = fixture[tab][-1]
        old = row[field]
        row[field] = value
        with pytest.raises(ValueError):
            dev.reconcile(fixture)
        row[field] = old
