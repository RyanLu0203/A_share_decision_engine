"""Recheck all archived monthly pairs and overlapping 36/60-month daily NAV windows."""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from collections.abc import Iterator
from io import BytesIO, TextIOWrapper
from math import isclose
from pathlib import Path

from ashare_decision_engine.backtest import paired_sensitivity as stats
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.reporting import diagnosis_trials as trials
from ashare_decision_engine.reporting.diagnosis_evidence import (
    Row,
    read_report,
    save_receipt,
    verified,
)
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-sensitivity"
LENGTHS = (36, 60)
type Account = tuple[str, int, int]


def _key(item: Row) -> Account:
    return item["rule"], int(item["slots"]), int(item["cost"])


def _rows(folder: Path, files: Row, name: str) -> Iterator[Row]:
    raw = verified(folder / name, files[name])
    with TextIOWrapper(BytesIO(raw), encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def calculate(root: Path, study: str) -> Row:
    grid = trials.load(root, study)
    folder = root / trials.GROUP / study
    manifest = json.loads(verified(folder / "manifest.json", study))
    files = manifest["files"]
    expected = {_key(a): a for a in grid["accounts"]}
    days: dict[Account, list[str]] = defaultdict(list)
    marks: dict[Account, list[float]] = defaultdict(lambda: [float(grid["capital"])])
    for r in _rows(folder, files, "daily.csv"):
        k = _key(r)
        if k not in expected or not grid["start"] <= r["signal_day"] < r["day"] <= grid["end"]:
            raise ValueError("unexpected or forward daily account row")
        days[k].append(r["day"])
        marks[k].append(float(r["nav"]))
    reference = days["C", 5, 1]
    if (
        set(days) != set(expected)
        or len(reference) != grid["sessions"]
        or not reference
        or reference[-1] != grid["end"]
        or any(d != reference for d in days.values())
    ):
        raise ValueError("different account calendars")
    ends = stats.month_ends(reference, grid["months"])
    series: dict[Account, dict[str, float]] = defaultdict(dict)
    for r in _rows(folder, files, "months.csv"):
        series[_key(r)][r["month"]] = float(r["net_return"])
    returns = {k: [monthly[d] for d in grid["months"]] for k, monthly in series.items()}
    paths = {}
    for k, account in expected.items():
        paths[k] = stats.windows(marks[k], ends, returns[k], LENGTHS)
        annual, loss = stats.period(marks[k], 0, ends[-1])
        metrics = account["metrics"]
        if not isclose(annual, metrics["annualized_return"], abs_tol=1e-11) or not isclose(
            loss, metrics["max_drawdown"], abs_tol=1e-11
        ):
            raise ValueError("daily sample does not replicate published metrics")
    tests = []
    for r in _rows(folder, files, "pairs.csv"):
        k = _key(r)
        other = (r["vs"], k[1], k[2])
        detail = stats.probability(returns[k], returns[other], r)
        tests.append(
            dict(
                rule=k[0],
                slots=k[1],
                cost=k[2],
                vs=other[0],
                **detail,
                sameDaily=marks[k] == marks[other],
                windows={
                    str(n): stats.compare_windows(paths[k][n], paths[other][n]) for n in LENGTHS
                },
            )
        )
    p = stats.holm([row["p"] if row["p"] is not None else 1.0 for row in tests])
    for row, value in zip(tests, p, strict=True):
        row["holm"] = None if row["identical"] else value
    return dict(
        version="diagnosis-sensitivity.v1",
        study=study,
        implementation=sha256_bytes(Path(__file__).read_bytes()),
        statistics=sha256_bytes(Path(stats.__file__).read_bytes()),
        start=grid["start"],
        end=grid["end"],
        periods=len(grid["months"]),
        family=len(tests),
        pairs=tests,
        development_only=True,
        point_in_time_certified=False,
        **PERMISSIONS,
    )


def run(root: Path, study: str, replay: str | None = None) -> str:
    record = calculate(root, study)
    if replay is None:
        return save_receipt(root, GROUP, record).stem
    if read_report(root, GROUP, replay) != record:
        raise ValueError("different sensitivity results")
    return replay


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, default=Path("data/reports"))
    parser.add_argument("--study", required=True)
    parser.add_argument("--replay")
    args = parser.parse_args()
    print(run(args.reports, args.study, args.replay))
