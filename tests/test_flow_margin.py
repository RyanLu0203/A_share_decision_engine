"""Offline capture, reconciliation and immutable replay of synthetic financing totals."""

import json
from datetime import date, datetime
from importlib import import_module
from pathlib import Path
from shutil import copytree

import pytest

from ashare_decision_engine.backtest.flow_context import Margin
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

FIRST, LAST, AS_OF = date(2024, 1, 2), date(2024, 3, 28), date(2024, 3, 29)
DAYS = [FIRST, LAST, AS_OF]
SH = (10_000_000, 300_000, 500_000)
SZ = (20_500_001, 1_000_100, 800_101)
SPOT = (21_000_000, 1_000_000)


@pytest.fixture
def feed(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    mod = import_module("flow_margin")
    monkeypatch.setattr(mod, "DATA", tmp_path)
    monkeypatch.setattr(mod, "ARCHIVE", tmp_path / "bronze" / "flow-v4")
    monkeypatch.setattr(mod, "START", date(2024, 1, 1))

    def shanghai(year):
        assert year == 2024
        rows = [
            dict(
                stockCode=None,
                opDate=d.strftime("%Y%m%d"),
                rzye=SH[0],
                rzmre=SH[1],
                rzche=SH[2],
                rqylje=100,
                rzrqjyzl=SH[0] + 100,
            )
            for d in (LAST, FIRST)
        ]
        return canonical_json_bytes(
            dict(
                stockCode="",
                tabType="",
                beginDate="20240101",
                endDate="20240328",
                actionErrors=[],
                fieldErrors={},
                result=rows,
                pageHelp=dict(data=rows, pageNo=1, pageCount=1, total=2),
            )
        )

    def eastmoney(year, market):
        assert year == 2024 and market in ("007", "001")
        balance, bought, repaid = SH if market == "007" else SZ
        rows = [
            dict(
                SCDM=market,
                DIM_DATE=f"{d} 00:00:00",
                RZYE=balance + int(market == "007" and d == LAST),
                RZMRE=bought,
                RZCHE=repaid,
                RZJME=bought - repaid,
            )
            for d in (FIRST, LAST)
        ]
        return canonical_json_bytes(
            dict(success=True, code=0, message="ok", result=dict(data=rows, pages=1, count=2))
        )

    def shenzhen(year):
        assert year == 2024
        return canonical_json_bytes(
            [
                {
                    "error": None,
                    "metadata": dict(
                        catalogid="1837_xxpl",
                        name="融资融券交易总量",
                        tabkey="tab1",
                        subname=FIRST.isoformat(),
                        cols=dict(jrrzye="融资余额<br>(亿元)", jrrzmr="融资买入额<br>(亿元)"),
                        conditions=[
                            dict(name="txtDate", defaultValue=FIRST.isoformat()),
                            dict(name="txtZqdm", defaultValue=""),
                        ],
                    ),
                    "data": [dict(jrrzye="0.21", jrrzmr="0.01")],
                }
            ]
        )

    monkeypatch.setattr(mod.sse, "fetch_year", shanghai)
    monkeypatch.setattr(mod.em, "fetch_year", eastmoney)
    monkeypatch.setattr(mod.szse, "fetch_year", shenzhen)
    return mod


def test_capture_and_offline_replay_preserve_provenance_and_conflicts(feed, monkeypatch, capsys):
    digest = feed.capture()
    folder = feed.ARCHIVE / digest
    assert digest == sha256_bytes((folder / "manifest.json").read_bytes())
    monkeypatch.setattr(feed, "_get", lambda *_: pytest.fail("network access on replay"))
    combined, receipt = feed.load_margin(digest, DAYS)
    assert combined == {day: Margin(30_500_001, 1_300_100, 1_300_101) for day in (FIRST, LAST)}
    assert combined[LAST].net == -1
    assert receipt["complete"] is True and receipt["point_in_time_certified"] is False
    assert receipt["audit"]["sse_over_em_sh_dates"] == [LAST.isoformat()]
    assert receipt["audit"]["szse_spot_balance_buy_gaps_cny"] == {
        FIRST.isoformat(): [-499_999, 100]
    }
    assert receipt["audit"]["shanghai_checked"] == receipt["audit"]["sessions"] == 2
    assert len(receipt["files"]) == 4
    printed = capsys.readouterr().out
    for key, (provider, year) in feed._parts().items():
        log = receipt["files"][key]
        assert log["provider"] == provider and log["url"] == feed.endpoint(provider, year)
        assert log["sha256"] == sha256_bytes((folder / key).read_bytes())
        assert log["observations"] == (1 if provider == "szse" else 2)
        assert datetime.fromisoformat(log["received_at"]).tzinfo
        assert f"{key} provisional" in printed
    for wrong in [DAYS[:-1], DAYS[1:], DAYS[::-1]]:
        with pytest.raises(ValueError):
            feed.load_margin(digest, wrong)


@pytest.mark.parametrize("source", ["em-sh", "em-sz", "szse", "sse"])
def test_rejects_missing_market_or_calendar_gap(feed, source):
    tables = {
        "sse": {FIRST: SH},
        "em-sh": {FIRST: SH},
        "em-sz": {FIRST: SZ},
        "szse": {FIRST: SPOT},
    }
    tables[source].clear()
    with pytest.raises(ValueError, match="calendar"):
        feed.combine(tables)


@pytest.mark.parametrize("delta", [-1_000_000, 1_000_000, -999_999, 999_999])
def test_display_unit_is_an_exclusive_bound_for_either_szse_field(feed, delta):
    for shifts in [(delta, 0), (0, delta)]:
        tables = {
            "sse": {FIRST: SH},
            "em-sh": {FIRST: SH},
            "em-sz": {FIRST: (SPOT[0] + shifts[0], SPOT[1] + shifts[1], SZ[2])},
            "szse": {FIRST: SPOT},
        }
        if abs(delta) >= 1_000_000:
            with pytest.raises(ValueError, match="precision"):
                feed.combine(tables)
        else:
            _, audit = feed.combine(tables)
            assert audit["szse_spot_balance_buy_gaps_cny"][FIRST.isoformat()] == list(shifts)


@pytest.mark.parametrize("case", ["timeout", "malformed", "disagreement"])
def test_retains_failed_receipt_and_partial_raw_data(feed, case, monkeypatch, capsys):
    sample = feed.szse.fetch_year(2024)

    def bad_sample(year):
        if case == "timeout":
            raise TimeoutError("sensitive request details")
        if case == "malformed":
            return b"{}"
        return sample.replace(b"0.21", b"0.25")

    monkeypatch.setattr(feed.szse, "fetch_year", bad_sample)
    with pytest.raises(ValueError, match="incomplete"):
        feed.capture()
    (folder,) = feed.ARCHIVE.iterdir()
    payload = (folder / "manifest.json").read_bytes()
    assert sha256_bytes(payload) == folder.name
    receipt = json.loads(payload)
    assert receipt["complete"] is False
    assert "sensitive request details" not in payload.decode() + capsys.readouterr().out
    assert (folder / "sse-2024.json").is_file()
    path = folder / "szse-2024.json"
    log = receipt["files"][path.name]
    if case == "timeout":
        assert not path.exists() and log["failure"] == "TimeoutError"
    elif case == "malformed":
        assert path.read_bytes() == b"{}" and log["failure"] == "ValueError"
        assert log["sha256"] == sha256_bytes(b"{}")
    else:
        assert path.is_file() and "precision" in receipt["audit"]["failed_check"]
    with pytest.raises(ValueError):
        feed.load_margin(folder.name, DAYS)


@pytest.mark.parametrize("filename", ["manifest.json", "sse-2024.json", "em-sz-2024.json"])
def test_rejects_raw_or_receipt_digest_mismatch(feed, filename):
    digest = feed.capture()
    path = feed.ARCHIVE / digest / filename
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        feed.load_margin(digest, DAYS)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("provider", "sse"),
        ("url", "https://example.invalid/"),
        ("observations", 2),
        ("observations", True),
        ("received_at", "2024-03-28T15:00:00"),
        ("received_at", "invalid"),
        ("failure", "TimeoutError"),
        ("point_in_time_certified", True),
        ("complete", False),
        ("version", "unknown"),
        ("as_of", "2024-03-28T15:00:00+08:00"),
        ("audit", {}),
        ("files", {}),
    ],
)
def test_recomputes_checks_even_with_a_new_receipt_digest(feed, field, bad):
    original = feed.ARCHIVE / feed.capture()
    receipt = json.loads((original / "manifest.json").read_bytes())
    target = receipt if field in receipt else receipt["files"]["szse-2024.json"]
    target[field] = bad
    payload = canonical_json_bytes(receipt)
    changed = feed.ARCHIVE / sha256_bytes(payload)
    copytree(original, changed)
    (changed / "manifest.json").write_bytes(payload)
    with pytest.raises(ValueError):
        feed.load_margin(changed.name, DAYS)
