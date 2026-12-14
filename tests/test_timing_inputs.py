"""Synthetic receipts and reference ledgers, without provider access."""

import json
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from runpy import run_path

import pytest

_api = run_path(str(Path(__file__).resolve().parents[1] / "scripts/timing_inputs.py"))
load_reference = _api["load_reference"]
check_baseline = _api["check_baseline"]


def _archive(tmp_path, *, scope=None, change=None):
    # All sessions are artificial weekdays, retain the last weekday of every month.
    first, end = date(2014, 5, 5), date(2024, 3, 29)
    days = [first + timedelta(days=i) for i in range((end - first).days + 1)]
    days = [d for d in days if d.weekday() < 5]
    month_ends = list({d.strftime("%Y-%m"): d for d in days}.values())
    skip = set([d for d in days[1:] if d not in month_ends and d.day > 2][: len(days) - 2413])
    sessions = [d for d in days if d not in skip]
    bank = tmp_path / "archive.duckdb"
    bank.write_bytes(b"synthetic")
    targets = ["mode,slots,model,formation,names,codes"]
    daily = ["mode,slots,model,cost,day,nav,cash,claims,names,stale,holdings,traded,fees,slip"]
    for k in (5, 8):
        for d in [date(2014, 4, 30), *month_ends[:-1]]:
            targets.append(f"primary,{k},C,{d},1,000001")
        for cost in (1, 2):
            daily.extend(
                f"primary,{k},C,{cost},{day},100000,100000,0,0,0,{{}},0,0,0" for day in sessions
            )
    targets.append("primary,5,B,2014-04-30,1,600000")
    if change:
        change(targets, daily)
    files = {
        name: ("\n".join(rows) + "\n").encode("utf-8-sig")
        for name, rows in (("targets.csv", targets), ("daily.csv", daily))
    }
    manifest = {
        **_api["_SCOPE"],
        "files": {k: sha256(v).hexdigest() for k, v in files.items()},
        "sha256": {"database/fin3083.duckdb": sha256(bank.read_bytes()).hexdigest()},
        **(scope or {}),
    }
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    folder = tmp_path / sha256(raw).hexdigest()
    folder.mkdir()
    for name, b in {**files, "manifest.json": raw}.items():
        (folder / name).write_bytes(b)
    return folder, bank


def test_valid_scope_and_four_ledgers(tmp_path):
    folder, db = _archive(tmp_path)
    plans, ledgers, receipt = load_reference(folder, db)
    assert receipt["execution_authorized"] is False
    assert len(plans[5]) == len(plans[8]) == 119
    assert plans[5][date(2014, 4, 30)] == ["000001"]
    assert ledgers.keys() == {(5, 1), (5, 2), (8, 1), (8, 2)}
    for saved in ledgers.values():
        assert len(saved) == 2413
        check_baseline([{**row, "holdings": {}, "names": 0} for row in saved], saved)


@pytest.mark.parametrize("filename", ["manifest.json", "daily.csv", "targets.csv", "database"])
def test_tamper_detection(tmp_path, filename):
    folder, db = _archive(tmp_path)
    path = db if filename == "database" else folder / filename
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match=r"digest mismatch|damaged"):
        load_reference(folder, db)


@pytest.mark.parametrize(
    "override", [{"policy": "other"}, {"as_of": "2025-01-01"}, {"execution_authorized": 0}]
)
def test_unsigned_policy_and_clock_changes(tmp_path, override):
    with pytest.raises(ValueError, match="scope"):
        load_reference(*_archive(tmp_path, scope=override))


@pytest.mark.parametrize(
    "change",
    [
        lambda p, d: p.append(p[1]),
        lambda p, d: p.pop(1),
        lambda p, d: p.__setitem__(1, p[1].replace("000001", "688001")),
        lambda p, d: p.__setitem__(1, p[1].replace(",1,000001", ",2,000001|000001")),
        lambda p, d: d.pop(),
        lambda p, d: d.__setitem__(1, d[2]),
        lambda p, d: d.__setitem__(-1, d[-2]),
        lambda p, d: d.__setitem__(-1, d[-1].replace("100000", "NaN")),
    ],
)
def test_malformed_reference_rejected_even_with_correct_hash(tmp_path, change):
    with pytest.raises(ValueError):
        load_reference(*_archive(tmp_path, change=change))


def test_no_relative_tolerance_or_same_count_substitution():
    row = dict(
        day="2014-05-05",
        nav=100000,
        cash=90000,
        claims=0,
        names=1,
        stale=0,
        holdings={"600001": 100},
        traded=10000,
        fees=5,
        slip=5,
    )
    saved = [{k: (json.dumps(v) if isinstance(v, dict) else str(v)) for k, v in row.items()}]
    check_baseline([{**row, "nav": 100000.00000005}], saved)
    for bad in (
        {"day": "2014-05-06"},
        {"holdings": {"600002": 100}},
        {"stale": 1},
        {"nav": 100000.000001},
        {"fees": float("nan")},
        {"slip": 6},
        {"claims": 1},
        {"traded": 9999},
        {"cash": 80000},
    ):
        with pytest.raises(ValueError, match="baseline"):
            check_baseline([{**row, **bad}], saved)
    with pytest.raises(ValueError, match="length"):
        check_baseline([], saved)
