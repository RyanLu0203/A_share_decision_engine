"""Bounded synthetic source capture and immutable V3 rate replay."""

import json
from datetime import date, datetime
from importlib import import_module
from itertools import pairwise
from pathlib import Path
from shutil import copytree

import pytest

from ashare_decision_engine.backtest.macro_context import Curve
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

DAY = date(2024, 3, 29)
ROW = {
    "qxmc": "中债国债收益率曲线",
    "workTime": DAY.isoformat(),
    "oneYear": "2.50",
    "tenYear": "3.75",
}


@pytest.fixture
def rates(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    mod = import_module("macro_rates")
    monkeypatch.setattr(mod, "DATA", tmp_path)
    monkeypatch.setattr(mod, "ARCHIVE", tmp_path / "bronze" / "macro-v3")

    def forbid(*args, **kwargs):
        raise AssertionError("unexpected network access")

    monkeypatch.setattr(mod, "_download", forbid)
    monkeypatch.setattr(mod, "fetch_shibor", forbid)
    return mod


def test_download_ranges_are_disjoint_and_clipped_to_development_period(rates):
    parts = rates._parts()
    assert len(parts) == 22
    for source in ("chinabond", "shibor"):
        intervals = sorted((a, b) for provider, a, b in parts.values() if provider == source)
        assert intervals[0][0] == date(2014, 4, 2) and intervals[-1][1] == DAY
        assert all(a <= b and a.year == b.year for a, b in intervals)
        assert all((a - b).days == 1 for (_, b), (a, _) in pairwise(intervals))


@pytest.mark.parametrize(
    "data",
    [
        b"[]",
        b"{}",
        b"[null]",
        json.dumps([ROW, ROW]).encode(),
        json.dumps([{**ROW, "qxmc": "wrong"}]).encode(),
        json.dumps([{**ROW, "oneYear": None}]).encode(),
        json.dumps([{**ROW, "oneYear": "NaN"}]).encode(),
        json.dumps([{**ROW, "tenYear": "1.0%"}]).encode(),
        json.dumps([{**ROW, "workTime": "2024-04-01"}]).encode(),
        json.dumps([ROW]).replace('"2.50"', '"2.50","oneYear":"2.25"').encode(),
    ],
)
def test_reject_bad_curves(rates, data):
    with pytest.raises(ValueError):
        rates.parse_curve(data, DAY, DAY)


@pytest.fixture
def feed(monkeypatch, rates):
    monkeypatch.setattr(rates, "START", DAY)

    def bond(provider, params):
        assert provider == "chinabond"
        assert params == dict(startDate=str(DAY), endDate=str(DAY), gjqx="0", locale="cn_ZH")
        return json.dumps([ROW])

    def bank(start, end):
        assert start == end == DAY
        return b"synthetic shibor workbook"

    def parse(raw, start, end):
        assert start == end == DAY and raw == b"synthetic shibor workbook"
        return {DAY: 0.02}

    monkeypatch.setattr(rates, "_download", bond)
    monkeypatch.setattr(rates, "fetch_shibor", bank)
    monkeypatch.setattr(rates, "parse_shibor", parse)
    return rates


def test_roundtrip_is_offline_and_preserves_sources(feed, monkeypatch):
    digest = feed.capture()
    monkeypatch.setattr(feed, "_request", lambda *_: pytest.fail("offline replay requested data"))
    curves, shibor, receipt = feed.load_rates(digest)
    assert curves == {DAY: Curve(0.025, 0.0375)} and shibor == {DAY: 0.02}
    assert receipt["complete"] is True and receipt["point_in_time_certified"] is False
    assert receipt["endpoints"] == feed.SOURCES
    folder = feed.ARCHIVE / digest
    assert digest == sha256_bytes((folder / "manifest.json").read_bytes())
    for name, record in receipt["files"].items():
        assert datetime.fromisoformat(record["received_at"]).tzinfo
        assert record["sha256"] == sha256_bytes((folder / name).read_bytes())
        assert record["observations"] == 1


def test_partial_failure_retains_success_and_sanitized_receipt(feed, monkeypatch, capsys):
    def fail(*args):
        raise TimeoutError("sensitive details")

    monkeypatch.setattr(feed, "fetch_shibor", fail)
    with pytest.raises(ValueError, match="incomplete"):
        feed.capture()
    (folder,) = feed.ARCHIVE.iterdir()
    body = (folder / "manifest.json").read_text()
    receipt = json.loads(body)
    assert receipt["complete"] is False
    assert "sensitive details" not in body + capsys.readouterr().out
    assert receipt["files"]["shibor-2024.xlsx"]["failure"] == "TimeoutError"
    assert (folder / "chinabond-2024.json").exists() and not (folder / "shibor-2024.xlsx").exists()
    with pytest.raises(ValueError):
        feed.load_rates(folder.name)


@pytest.mark.parametrize("name", ["manifest.json", "chinabond-2024.json", "shibor-2024.xlsx"])
def test_reject_tampered_receipt_or_raw_bytes(feed, name):
    digest = feed.capture()
    path = feed.ARCHIVE / digest / name
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        feed.load_rates(digest)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "shibor"),
        ("observations", True),
        ("observations", 2),
        ("start", "2014-04-02"),
        ("failure", "TimeoutError"),
        ("point_in_time_certified", True),
        ("complete", False),
        ("endpoints", {}),
        ("as_of", "2024-04-01T15:00:00+08:00"),
    ],
)
def test_rehashed_but_incompatible_receipt_is_rejected(feed, field, value):
    original = feed.ARCHIVE / feed.capture()
    receipt = json.loads((original / "manifest.json").read_text())
    target = receipt if field in receipt else receipt["files"]["chinabond-2024.json"]
    target[field] = value
    data = canonical_json_bytes(receipt)
    changed = feed.ARCHIVE / sha256_bytes(data)
    copytree(original, changed)
    (changed / "manifest.json").write_bytes(data)
    with pytest.raises(ValueError):
        feed.load_rates(changed.name)
