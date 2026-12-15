"""Prospective, first-observation-only event comparisons. No readiness inferred from fixtures."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

import pytest

from ashare_decision_engine.features import event_comparison as experiment
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.reporting import diagnosis_agent_audit as audit
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from test_diagnosis_panel import DAY, market_race
from test_public_research import layout as layout

AS_OF = "2025-06-30T18:00:00+08:00"
SIGNAL = "2025-05-09"
DAYS = [str(date(2025, 5, 9) + timedelta(days=i)) for i in range(45) if i % 7 not in {1, 2}]


def sample(symbol, direction, score=78):
    return dict(
        symbol=symbol,
        day="2025-05-08",
        observed="2025-05-08T19:00:00+00:00",
        sha="receipt" + symbol,
        result=dict(state="WAIT", baseline="WAIT"),
        comparison=dict(industry="同行业", value=score, timing=67),
        eventReceipt="event" + symbol,
        eventLabels=[direction],
    )


def test_first_record_only_control_balance_and_no_replacement():
    one = sample("A", "正向")
    two = sample("B", "负向", 73)
    third = sample("C", "中性", 77)
    stale = sample("D", "负向") | {"observed": "2025-05-09T19:00:00+00:00"}
    far = sample("E", "正向", 99)
    veto = sample("F", "负向") | {"result": {"state": "VETO", "baseline": "WAIT"}}
    other = sample("G", "负向")
    other["comparison"]["industry"] = "非同行业"
    empty = sample("H", "不确定")
    only_titles = sample("I", "负向") | {"eventReceipt": None}
    repeated = one | {
        "observed": "2025-05-10T15:30:00+08:00",
        "sha": "changed",
        "eventLabels": ["负向"],
    }
    pairs, counts = experiment.match(
        [repeated, one, two, third, stale, far, veto, other, empty, only_titles]
    )
    assert counts == dict(
        total=10, eligible=6, pairs=1, unmatched=4, excluded=2, repeated=1, withoutModel=1
    )
    assert pairs[0]["higher"]["symbol"] == "A" and pairs[0]["lower"]["symbol"] == "C"
    assert pairs[0]["date"] == SIGNAL


def test_forward_paths_are_after_observation_and_cannot_use_missing_data():
    history = [sample("A", "正向"), sample("B", "负向")]
    market_data = {d: {"A": ["10", "1"], "B": ["10", "0"]} for d in DAYS}
    market_data[DAYS[1]]["A"][1] = "80"
    outcome = experiment.compare(history, DAYS, market_data, AS_OF)
    assert [r["sessions"] for r in outcome["horizons"]] == [3, 5, 10, 20]
    assert all(r["observed"] == 1 for r in outcome["horizons"])
    trial = outcome["pairs"][0]["outcomes"]["3"]
    assert trial["start"] == DAYS[1] and trial["end"] == DAYS[4] and trial["availableAt"] == AS_OF
    assert trial["differenceBps"] == pytest.approx((1.01**3 - 1) * 5000)
    assert outcome["evidence"] == "DESCRIPTIVE_ONLY" and outcome["newsWeight"] == 0
    assert all(outcome[k] is False for k in PERMISSIONS)
    missing = deepcopy(market_data)
    missing[DAYS[3]]["A"][1] = None
    invalid = experiment.compare(history, DAYS[:8], missing, AS_OF)
    assert invalid["horizons"][0]["incomplete"] == 1 and invalid["horizons"][-1]["pending"] == 1
    assert invalid["horizons"][0]["meanDailyDifferenceBps"] is None
    assert (
        experiment.compare(history, DAYS[1:], market_data, AS_OF)["horizons"][0]["outsideWindow"]
        == 1
    )


def test_no_samples_no_claim_clock_and_immutable_replay(monkeypatch, layout):
    monkeypatch.setattr(market, "race_quotes", market_race)
    panel = market.capture(layout.reports, until=DAY)
    with pytest.raises(ValueError):
        audit.audit(layout, panel, datetime.fromisoformat("2021-01-02T00:00:00+08:00"))
    with pytest.raises(ValueError):
        audit.audit(layout, panel, datetime(2025, 5, 8))
    case = audit.audit(layout, panel, datetime.now(UTC))
    assert case["evidence"] == "INSUFFICIENT" and case["coverage"]["eligible"] == 0
    assert audit.replay(layout, case["sha"]) == case
    altered = read_report(layout.reports, audit.GROUP, case["sha"])
    altered["evidence"] = "VERIFIED"
    bad = save_receipt(layout.reports, audit.GROUP, altered)
    with pytest.raises(ValueError):
        audit.replay(layout, bad.stem)


def test_paid_opinion_audit_replays_original_evidence_once_per_bundle(monkeypatch, layout):
    """Synthetic transport. A second save cannot create an extra observation."""
    import test_diagnosis_agent as agent
    from ashare_decision_engine.reporting import diagnosis_opinions as opinions
    from ashare_decision_engine.reporting import diagnosis_research

    monkeypatch.setattr(market, "race_quotes", market_race)
    panel = market.capture(layout.reports, until=DAY)
    data = agent.fixture()
    context = data["center"]["research"][agent.SYM]
    reply = agent.response()
    reply["items"][1]["label"] = "正向"
    monkeypatch.setattr(agent, "response", lambda: reply)
    calls = agent.mock_api(monkeypatch)
    model = agent.engine.study(layout, context["news"], agent.facts(), repo=None, **agent.APPROVED)
    assert not model["error"] and model["groups"][0]["label"] == "正向"

    def save(model):
        return opinions.save(
            layout, data, agent.BUNDLE, agent.SYM, detail=None, context=context, model=model
        )

    plain = save(None)
    before = datetime.now(UTC)
    saved = save(model)
    save(model)
    restores = []

    def replay_bundle(_layout, sha, *, replay):
        assert _layout == layout and replay and sha == agent.BUNDLE
        restores.append(sha)
        return deepcopy(data)

    monkeypatch.setattr(audit, "restore", replay_bundle)
    monkeypatch.setattr(diagnosis_research, "research", lambda *_: deepcopy(context))
    early = audit.audit(layout, panel, before)
    assert early["opinions"] == [plain["sha"]] and not restores
    case = audit.audit(layout, panel, datetime.now(UTC))
    assert case["coverage"] == dict(
        total=3, withoutModel=1, repeated=1, eligible=1, excluded=0, pairs=0, unmatched=1
    )
    assert restores == [agent.BUNDLE]
    assert audit.replay(layout, case["sha"]) == case and len(calls) == 1

    # Neither a rewritten direction nor a comparison made before that save may pass.
    altered = read_report(layout.reports, opinions.GROUP, saved["sha"])
    altered["eventLabels"] = ["负向"]
    bad = save_receipt(layout.reports, opinions.GROUP, altered)
    with pytest.raises(ValueError, match="replay mismatch"):
        audit.audit(layout, panel, datetime.now(UTC))
    assert audit.replay(layout, case["sha"]) == case
    for refs, reason in (([saved["sha"]], "later opinion"), ([bad.stem] * 2, "duplicate")):
        edited = read_report(layout.reports, audit.GROUP, early["sha"])
        edited["opinions"] = refs
        invalid = save_receipt(layout.reports, audit.GROUP, edited)
        with pytest.raises(ValueError, match=reason):
            audit.replay(layout, invalid.stem)
    assert len(calls) == 1
