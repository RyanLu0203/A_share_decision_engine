"""Control checks and ex-post reporting use separate clocks."""

from pathlib import Path
from runpy import run_path

import pytest

from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes


@pytest.fixture
def study(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    return run_path(str(scripts / "macro_study.py"))


def test_windows_exclude_incomplete_and_straddling_spells(study):
    subset = study["_segments"]
    windows = [
        dict(
            cut_day="2018-01-01",
            restore_day="2018-02-01",
            complete=True,
            excess_r6=0.05,
            lead_sessions=1,
        ),
        dict(
            cut_day="2019-04-01",
            restore_day="2019-05-03",
            complete=True,
            excess_r6=0.6,
            lead_sessions=5,
        ),
        dict(
            cut_day="2019-06-01",
            restore_day="2019-07-01",
            complete=True,
            excess_r6=-0.1,
            lead_sessions=None,
        ),
        dict(
            cut_day="2021-01-01", restore_day=None, complete=False, excess_r6=1, lead_sessions=None
        ),
    ]
    assert subset(windows, True) == dict(count=1, early=1, wins=1, mean_vs_r6=0.05)
    assert subset(windows, False) == dict(count=1, early=0, wins=0, mean_vs_r6=-0.1)
    assert subset(windows, None)["count"] == 3
    assert subset(windows[1:], True)["mean_vs_r6"] is None


def test_concentration_excludes_only_one_return_and_preserves_holdings(study):
    relative = study["_concentration"]
    strategy = dict(months=["2020-01", "2020-02", "2020-03"], monthly_returns=[0.2, -0.2, 0.1])
    ref = dict(months=strategy["months"], monthly_returns=[0, 0.1, 0.1])
    r = relative(strategy, ref)
    assert r["best_month"] == "2020-01"
    assert r["wealth_vs_r6"] == pytest.approx(1.2 * 0.8 / 1.1 - 1)
    assert r["without_best"] == pytest.approx(0.8 / 1.1 - 1)
    assert r["without_feb2020"] == pytest.approx(0.2)
    assert strategy["monthly_returns"] == [0.2, -0.2, 0.1]
    with pytest.raises(ValueError):
        relative(strategy, dict(ref, months=["2020-01", "2020-03"]))


def test_invalid_v2_control_ledger_never_enters_accounts(study, tmp_path, monkeypatch):
    import macro_inputs as inputs

    monkeypatch.setattr(inputs, "V2", tmp_path)
    data = b"mode,rule,slots,cost\n"
    body = canonical_json_bytes(
        dict(
            version=inputs.VERSION,
            as_of=inputs.AS_OF,
            development_only=True,
            execution_authorized=False,
            files={"daily.csv": sha256_bytes(data)},
        )
    )
    digest = sha256_bytes(body)
    folder = tmp_path / digest
    folder.mkdir()
    (folder / "manifest.json").write_bytes(body)
    (folder / "daily.csv").write_bytes(data)
    with pytest.raises(ValueError, match="missing V2"):
        inputs._prior(digest)
    (folder / "daily.csv").write_bytes(data + b" ")
    with pytest.raises(ValueError, match="corrupt V2"):
        inputs._prior(digest)
    (folder / "manifest.json").write_bytes(body + b" ")
    with pytest.raises(ValueError, match="receipt"):
        inputs._prior(digest)
