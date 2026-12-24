"""Cross-sectional ranks and participation are a read-only presentation layer."""

from copy import deepcopy
from datetime import date, timedelta

import pytest

from ashare_decision_engine.features import market_heat as heat
from ashare_decision_engine.features.entry_conditions import PERMISSIONS, RULES
from ashare_decision_engine.reporting import diagnosis_center as center
from ashare_decision_engine.reporting import diagnosis_demo as demo
from ashare_decision_engine.reporting import diagnosis_workbench as bench
from ashare_decision_engine.reporting.diagnosis_evidence import publish
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes
from test_public_research import layout as layout


def panel(n=11):
    days = [(date(2025, 11, 1) + timedelta(i)).isoformat() for i in range(61)]
    stocks = [dict(id=str(i), industry="Z", sector="Example") for i in range(n)]
    rows = {
        s["id"]: dict(
            symbol=s["id"],
            tech={"index": [100.0] * 61},
            daily=0.0,
            close=3.0,
            issues=[],
            suspended=False,
            riskLabel=False,
        )
        for s in stocks
    }
    c = dict(
        panel="receipt",
        policy=deepcopy(RULES),
        through=days[-1],
        market=dict(days=days, day=days[-1]),
        rows=rows,
    )
    return dict(center=c, stocks=stocks, date=days[-32])


def test_flat_tape_and_coverage_boundaries_never_zero_fill():
    data = panel(15)
    c = data["center"]
    for key in ("0", "1", "2"):
        del c["rows"][key]
    copy = deepcopy(data)
    obs = heat.market_heat(data)
    assert data == copy
    assert all(obs[k] is False for k in PERMISSIONS)
    p = obs["sectors"]["Z"]
    assert p == {"name": "Example", **obs["market"]}
    assert p["series"] == [50] * 21
    assert p["phase"] == "STEADY" and p["change"] == 0
    assert p["atLeast"] and p["consecutive"] == 16
    assert p["rising"] == p["above"] == 6 and (p["valid"], p["total"]) == (12, 15)
    assert (obs["days"][0], obs["days"][-1]) == (c["market"]["days"][-21], c["through"])
    assert len(obs["stocks"]) == 12
    assert obs["stocks"]["3"]["peers"] == 11
    assert obs["stocks"]["3"]["series"] == [50] * 21
    del c["rows"]["3"]
    thin = heat.market_heat(data)
    assert thin["sectors"]["Z"] == dict(name="Example", total=15, valid=11)
    assert thin["market"] == dict(total=15, valid=11)
    assert not thin["stocks"]


def test_relative_rank_excludes_self_handles_ties_and_never_reads_news():
    data = panel()
    c = data["center"]
    # One leader and two laggards. The other eight names outrank two and tie seven.
    for i, v in enumerate([115, 90, 90]):
        c["rows"][str(i)]["tech"]["index"][-1] = v
    expected = heat.market_heat(data)
    x = expected["stocks"]
    assert x["0"]["rank20"] == x["0"]["rank5"] == 100
    assert x["0"]["return20"] == x["0"]["return5"] == 15
    assert x["0"]["phase"] == "WARMING" and x["0"]["consecutive"] == 1
    assert x["1"]["phase"] == "COOLING" and x["1"]["change"] == -45
    assert x["1"] == x["2"] and x["2"]["rank20"] == 5
    assert x["3"]["rank5"] == 55
    assert expected["sectors"]["Z"]["series"][-1] == 45.5
    data["stocks"].reverse()
    c.update(agents={"0": "good"}, details={"1": "bad"}, reports={"0": {"state": "PAPER"}})
    assert heat.market_heat(data) == expected


def test_distinct_horizons_and_industries_are_isolated():
    data = panel(21)
    for s in data["stocks"][11:]:
        s.update(industry="X", sector="Thin")
        data["center"]["rows"][s["id"]]["tech"]["index"][-1] = 120
    series = data["center"]["rows"]["0"]["tech"]["index"]
    series[-21], series[-6], series[-1] = 120, 90, 99
    observed = heat.market_heat(data)
    x = observed["stocks"]["0"]
    assert (x["rank5"], x["rank20"], x["series"][-1]) == (100, 0, 50)
    assert (x["return5"], x["return20"]) == (10, -17.5)
    assert observed["sectors"]["Z"]["series"][-1] == 50
    assert observed["sectors"]["X"]["series"][-1] == 100
    assert observed["market"]["series"][-1] == 73.8
    assert set(observed["stocks"]) == {str(i) for i in range(11)}
    # Displaying today's path must not silently introduce tomorrow's quote.
    before = observed["stocks"]["1"]["series"][:-1]
    series[-1] = 150
    assert heat.market_heat(data)["stocks"]["1"]["series"][:-1] == before


@pytest.mark.parametrize(
    ("level", "change", "label"),
    [
        (30, 0, "LOW"),
        (70, 0, "HIGH"),
        (30.1, 9.9, "STEADY"),
        (69.9, -9.9, "STEADY"),
        (80, -10, "COOLING"),
        (20, 10, "WARMING"),
    ],
)
def test_phase_movement_has_precedence(level, change, label):
    assert heat._phase(level, change) == label


@pytest.mark.parametrize(
    "patch",
    [
        {"suspended": True},
        {"symbol": "other"},
        {"issues": ["identity"]},
        {"riskLabel": True},
        {"close": None},
        {"daily": float("nan")},
        {"tech": None},
        {"tech": {"index": [100] * 60}},
        {"tech": {"index": [100] * 62}},
        {"tech": {"index": [101] * 61}},
        *[{"tech": {"index": [100] * 60 + [v]}} for v in (None, -1, 0, True, float("inf"))],
    ],
)
def test_bad_member_stays_in_denominator_and_leaves_no_fake_percentile(patch):
    data = panel()
    data["center"]["rows"]["0"].update(patch)
    out = heat.market_heat(data)
    assert out["market"]["valid"] == 10
    assert out["sectors"]["Z"]["total"] == 11
    assert not out["stocks"]
    data["stocks"][1]["industry"] = "--"
    out = heat.market_heat(data)
    assert "series" not in out["sectors"]["Z"] and out["market"]["total"] == 11


@pytest.mark.parametrize(
    "defect",
    ["old", "future", "reorder", "duplicate", "short", "bad", "day", "rows", "peers", "coverage"],
)
def test_clock_and_safety_policy_fail_closed(defect):
    data = panel()
    c = data["center"]
    days = c["market"]["days"]
    if defect == "old":
        data["date"] = days[-33]
    elif defect == "future":
        data["date"] = "2026-01-01"
    elif defect == "reorder":
        days[3], days[4] = days[4], days[3]
    elif defect == "duplicate":
        days[2] = days[3]
    elif defect == "short":
        days.pop(0)
    elif defect == "bad":
        days[2] = "2025-02-29"
    elif defect == "day":
        c["through"] = days[-2]
    elif defect == "rows":
        del c["rows"]
    elif defect == "peers":
        c["policy"]["minPeers"] = 2
    else:
        c["policy"]["minCoverage"] = 0.5
    result = heat.market_heat(data)
    assert result["status"] == "STALE_OR_INCOMPLETE"
    assert not {"sectors", "stocks", "market"}.intersection(result)


def test_unstable_membership_blocks_the_display():
    data = panel()
    data["stocks"].append(data["stocks"][0])
    assert heat.market_heat(data)["status"] == "DUPLICATE"
    data["stocks"].pop()
    data["stocks"][1]["sector"] = "conflicting name"
    assert heat.market_heat(data)["status"] == "CONFLICTING_INDUSTRY"


def test_legacy_center_payload_cannot_be_substituted_in_a_new_shell(layout, monkeypatch):
    layout.reports.mkdir(parents=True)
    old = {"center": {"opinions": {}}, "focus": {"version": 1}}
    live = {**old, "marketHeat": {"version": heat.VERSION}}
    monkeypatch.setattr(center, "page_parts", lambda _: (b"new{{DATA}}.", live))
    monkeypatch.setattr(center, "_EARLIER", {sha256_bytes(b"old{{DATA}}.")})

    def matches(raw):
        stamp = publish(layout.reports, center.GROUP, raw, "html").stem
        return center._matches_view(layout, old, stamp)

    assert matches(b"new" + demo.escaped(live) + b".")
    assert matches(b"old" + demo.escaped(old) + b".")
    assert not matches(b"new" + demo.escaped(old) + b".")
    assert not matches(b"new" + demo.escaped({**old, "marketHeat": {}}) + b".")
    assert not matches(b"old" + demo.escaped(live) + b".")
    assert not matches(b"unknown" + demo.escaped(old) + b".")


def test_legacy_workbench_requires_exact_historical_shell_and_payload(layout, monkeypatch):
    data = dict(center={}, focus={"name": "<example>"})
    meta = dict(seed="s", workspace="w", observed="2021-01-01T00:00:00+00:00")
    receipt = dict(**meta, html="page", content=sha256_bytes(canonical_json_bytes(data)))
    monkeypatch.setattr(bench, "read_report", lambda *_: receipt)
    monkeypatch.setattr(bench, "compose", lambda *_, **__: data)
    monkeypatch.setattr(bench, "summary", lambda _: meta)
    monkeypatch.setattr(bench, "render", lambda _: b"current")
    monkeypatch.setattr(bench, "_PRE_HEAT_SHELL", sha256_bytes(b"prior{{DATA}}."))
    monkeypatch.setattr(
        bench, "view_payload", lambda item, *, include_heat: {} if include_heat else item
    )
    old = b"prior" + demo.escaped(data) + b"."
    for page in (old, b"current"):
        monkeypatch.setattr(bench, "verified", lambda *_, html=page: html)
        assert bench.replay(layout, "stamp") == receipt
    for page in (old + b".", old.replace(b"example", b"other"), old + old):
        monkeypatch.setattr(bench, "verified", lambda *_, html=page: html)
        with pytest.raises(ValueError, match="template"):
            bench.replay(layout, "stamp")


@pytest.mark.parametrize("sign", [-1, 1])
def test_midpoint_does_not_create_a_false_relative_leader(sign):
    data = panel()
    values = data["center"]["rows"]["0"]["tech"]["index"]
    # The five-day change is exactly ±2.83225%, a midpoint to four decimals.
    values[-1] = 100 + sign * 2.83225
    data["center"]["rows"]["1"]["tech"]["index"][-1] = 100 + sign * 2.8322
    stock = heat.market_heat(data)["stocks"]
    assert stock["0"]["return5"] == stock["1"]["return5"] == sign * 2.8322
    assert stock["0"]["rank5"] == stock["1"]["rank5"] == (95 if sign == 1 else 5)
    assert heat._ratio(sign * 155, 100) == sign * 1.6
