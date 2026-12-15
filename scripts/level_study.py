"""Retrospective price-level checks on a pinned diagnosis archive. No orders or model calls."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.level_study import (
    BLOCKS,
    DRAWS,
    SEED,
    VERSION,
    WINDOW,
    collect,
    summarize,
)
from ashare_decision_engine.interfaces.daily_intake_cli import _context
from ashare_decision_engine.orchestration.diagnosis_market import load_panel
from ashare_decision_engine.reporting.diagnosis_center import restore
from ashare_decision_engine.reporting.diagnosis_evidence import Row


def run(bundle: str, at: datetime) -> Row:
    if at.utcoffset() is None or at > datetime.now(UTC):
        raise ValueError("past or present observation time with time zone required")
    _, layout = _context(Path.cwd())
    data = restore(layout, bundle, replay=True)
    center = data["center"]
    if data["sample"] or not center.get("research"):
        raise ValueError("archived public daily candles required")
    panel = load_panel(layout.reports, center["panel"])
    clocks = [panel.observed, *(r["observed"] for r in center["research"].values())]
    if max(map(datetime.fromisoformat, clocks)) > at:
        raise ValueError("observations postdate the requested review")
    charts = {s: row["candles"]["day"] for s, row in center["research"].items()}
    raw, checked, excluded = collect(charts, panel.days, panel.prices)
    if len(raw) + excluded.total() != len(charts) * (len(panel.days) - WINDOW):
        raise ValueError("coverage mismatch")
    return dict(
        version=VERSION,
        bundle=bundle,
        panel=center["panel"],
        asOf=at.isoformat(),
        observedThrough=max(map(datetime.fromisoformat, clocks)).isoformat(),
        sources={s: r["sha"] for s, r in center["research"].items()},
        warnings=["RETROSPECTIVE_SELECTED_UNIVERSE", "UNADJUSTED_PRICES", "NO_EXECUTION_TEST"],
        calendar=panel.days,
        sessions=panel.days[WINDOW:],
        history=WINDOW,
        symbols=len(charts),
        coverage=len(raw),
        exclusions=dict(excluded),
        sensitivityCoverage=len(checked),
        bootstrap=dict(seed=SEED, draws=DRAWS, blocks=BLOCKS),
        raw=summarize(raw),
        sensitivity=summarize(checked),
        **PERMISSIONS,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.bundle, args.as_of), sort_keys=True, allow_nan=False))
