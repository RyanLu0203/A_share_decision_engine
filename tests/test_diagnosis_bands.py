"""Next-session tests, with a common approach set and explicit outcomes for gaps."""

from copy import deepcopy
from datetime import date, timedelta

import pytest

from ashare_decision_engine.features import diagnosis_band_audit as audit
from ashare_decision_engine.features.diagnosis_zones import Candle, diagnose
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting import diagnosis_band_evidence as archive
from ashare_decision_engine.reporting.diagnosis_evidence import save_receipt

DAY = "2025-02-05"
PLAN = dict(
    on="2025-01-27",
    close=100,
    width=2,
    buffer=0.5,
    support={"swing": 95},
    resistance={"swing": 105},
)


@pytest.mark.parametrize(
    ("bar", "expected"),
    [
        ((100, 102, 95, 100), "not_reached"),
        ((103, 106, 102, 103), "open_in_or_past"),
        ((109, 110, 105, 107), "open_in_or_past"),
        ((100, 103, 99, 102), "rejected"),
        ((101, 110, 99, 103), "undecided"),
        ((100, 110, 99, 107.5), "undecided"),
        ((100, 110, 99, 107.6), "passed"),
    ],
)
def test_distinguish_gap_touch_and_penetration_symmetric(bar, expected):
    op, hi, lo, cl = bar
    assert audit.outcome(PLAN, "resistance", "swing", Candle(DAY, *bar, 10)) == expected
    inverse = Candle(DAY, 200 - op, 200 - lo, 200 - hi, 200 - cl, 10)
    assert audit.outcome(PLAN, "support", "swing", inverse) == expected
    assert (
        audit.outcome(dict(PLAN, support={"swing": None}), "support", "swing", inverse) == "absent"
    )
    with pytest.raises(ValueError, match="later"):
        audit.outcome(dict(PLAN, on=DAY), "support", "swing", inverse)


def test_frozen_levels_identical_to_diagnostic_on_both_later_paths():
    bars = []
    for i in range(125):
        d = (date(2024, 1, 1) + timedelta(days=i)).isoformat()
        price = 90 + abs((i % 12) - 6)
        bars.append(Candle(d, price, price + 1, price - 1, price, 1000))
    frozen = audit.freeze(bars)
    for close in (100, 80):
        z = diagnose([*bars, Candle(DAY, 90, 110, 75, close, 1200)], inspect_retests=False)
        for side in ("support", "resistance"):
            assert frozen[side]["swing"] == z[side]["level"]
        assert frozen["on"] == z["frozenAt"] and frozen["atr"] == z["priorAtr"]
    with pytest.raises(ValueError):
        audit.freeze(bars[:59])
    with pytest.raises(ValueError):
        audit.freeze([*bars, bars[-1]])


def test_paired_dates_exclude_gap_denominators_and_disputed_counts(tmp_path):
    result = {s + "/" + m: "rejected" for s in ("support", "resistance") for m in audit.METHODS}
    cases = [
        (f"2025-{i:02}-02", "company", {**result, "support/atr": "not_reached"})
        for i in range(1, 8)
    ]
    cases.append(("2025-01-02", "second", {**result, "support/pivot": "open_in_or_past"}))
    with pytest.raises(ValueError):
        audit.report([*cases, cases[0]])
    data = audit.report(cases)
    assert data["support"]["pairedCount"] == 7
    assert data["resistance"]["pairedCount"] == 8
    assert data["support"]["difference"]["atr"]["ci95PP"] == [100.0, 100.0]
    assert data["support"]["common"]["atr"]["rejectIfTouched"] is None
    study = dict(start="2024-12-01", end="2025-08-01", counts={"computed": 10}, sha="f" * 64)
    meta = dict(
        study=study["sha"], development_only=True, scheduled=10, missing=2, **data, **PERMISSIONS
    )
    sha = save_receipt(tmp_path, archive.GROUP, meta).stem
    assert archive.match(tmp_path, None) is None
    assert archive.match(tmp_path, study["sha"]) == sha
    assert archive.load(tmp_path, study, sha)["observations"] == 8
    with pytest.raises(ValueError, match="chronology"):
        archive.load(tmp_path, dict(study, end="2025-02-01"), sha)
    changed = deepcopy(meta)
    changed["resistance"]["common"]["swing"]["touched"] = 7
    altered = save_receipt(tmp_path, archive.GROUP, changed).stem
    with pytest.raises(ValueError, match="counts"):
        archive.load(tmp_path, study, altered)
    with pytest.raises(ValueError, match="ambiguous"):
        archive.match(tmp_path, study["sha"])
