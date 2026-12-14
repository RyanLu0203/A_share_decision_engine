"""Offline V3 receipt, baseline and cross-source checks for V4."""

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pytest

from ashare_decision_engine.backtest.flow_context import Margin, Sector, Sentiment
from ashare_decision_engine.backtest.regime import Participation
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.manifest import sha256_bytes

HASHES = {"regime": "a" * 64, "rates": "b" * 64}
MARGIN = "c" * 64
DAYS = [date(2014, 4, 2), date(2014, 4, 30), date(2014, 5, 5)]


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import flow_inputs

    monkeypatch.setattr(flow_inputs, "V3", tmp_path)
    monkeypatch.setattr(flow_inputs, "_ACCOUNT_DAYS", 1)
    monkeypatch.setattr(flow_inputs, "END", DAYS[-1])
    return flow_inputs


def _archive(api, *, scope=None, mode="exploratory", signal="2014-04-30"):
    accounts = [
        "mode,rule,slots,cost,day,signal_day,nav,cash,claims,names,stale,holdings,traded,fees,slip,"
        "budget,from_budget,level,buy_cny,sell_cny,blocked_orders,reason"
    ]
    for rule in ("C", "V1", "R6", "M0", "M3", "M7"):
        group = mode if rule == "M7" else "primary"
        for n in (5, 8):
            for c in (1, 2):
                accounts.append(
                    f"{group},{rule},{n},{c},2014-05-05,{signal},100,100,0,0,0,{{}},0,0,0,"
                    "0.5,1,1000,0,0,0,WAIT"
                )
    data = ("\n".join(accounts) + "\n").encode("utf-8-sig")
    manifest = {
        "version": api.VERSION,
        "as_of": api.AS_OF,
        "formation": api.START.isoformat(),
        "capital": api.CAPITAL,
        "status": "RESEARCH_ONLY_DEGRADED",
        "actionable": False,
        "policy_use_authorized": False,
        "point_in_time_certified": False,
        "execution_authorized": False,
        "development_only": True,
        "files": {"daily.csv": sha256_bytes(data)},
        "source_sha256": HASHES,
        "valuation": {"reviews": 119},
        **(scope or {}),
    }
    raw = canonical_json_bytes(manifest)
    folder = api.V3 / sha256_bytes(raw)
    folder.mkdir()
    (folder / "manifest.json").write_bytes(raw)
    (folder / "daily.csv").write_bytes(data)
    return folder


@pytest.fixture
def inputs(api, monkeypatch):
    archive = _archive(api)
    database = api.V3 / "synthetic.duckdb"
    duckdb.connect(str(database)).close()
    base = SimpleNamespace(
        provenance={"source_sha256": HASHES, "valuation": {"reviews": 119}},
        verify=Mock(),
        prior=SimpleNamespace(
            levels=dict.fromkeys(DAYS, 1000),
            breadth=dict.fromkeys(DAYS, Participation(0.5, 2, 100, None)),
        ),
    )
    sentiment = dict.fromkeys(DAYS, Sentiment(2, 100, 0.5, 0.5, 2, 0, 0, 0, 0, None, 0))
    monkeypatch.setattr(api.macro_inputs, "evidence", Mock(return_value=base))
    monkeypatch.setattr(api, "load_sentiment", Mock(return_value=(sentiment, {"sessions": 3})))
    sectors = {DAYS[-1]: Sector(0.5, 2, 10, None, None)}
    monkeypatch.setattr(api, "load_sectors", Mock(return_value=(sectors, {"sessions": 1})))
    margin = dict.fromkeys(DAYS[:-1], Margin(10, 3, 1))
    monkeypatch.setattr(api, "load_margin", Mock(return_value=(margin, {"complete": True})))
    return database, archive.name, MARGIN


def test_inherit_sources_and_chain_baselines(api, inputs):
    data = api.evidence(*inputs)
    api.macro_inputs.evidence.assert_called_once_with(inputs[0], HASHES["regime"], HASHES["rates"])
    api.load_margin.assert_called_once_with(MARGIN, DAYS)
    assert len(data.ledgers) == 24 and data.base.provenance["source_sha256"] == HASHES
    assert data.provenance["source_sha256"] == {
        **HASHES,
        "macro": inputs[1],
        "macro_daily": sha256_bytes((api.V3 / inputs[1] / "daily.csv").read_bytes()),
        "margin": MARGIN,
    }
    assert data.provenance["margin_receipt"]["complete"]
    assert list(data.sectors) == DAYS[-1:] and list(data.sentiment) == DAYS
    assert list(data.margin) == DAYS[:-1]

    row = dict(
        day="2014-05-05",
        signal_day="2014-04-30",
        nav=100,
        cash=100,
        claims=0,
        names=0,
        stale=0,
        holdings={},
        traded=0,
        fees=0,
        slip=0,
        budget=0.5,
        from_budget=1,
        level=1000,
        buy_cny=0,
        sell_cny=0,
        blocked_orders=0,
        reason="WAIT",
    )
    for key in data.ledgers:
        data.verify(key, [row])
    assert data.base.verify.call_count == 12
    assert {call.args[0][0] for call in data.base.verify.call_args_list} == {"C", "V1", "R6"}
    for k, bad in (("signal_day", "2014-05-05"), ("reason", "GO"), ("budget", 1), ("cash", 90)):
        with pytest.raises(ValueError):
            data.verify(("M7", 8, 2), [{**row, k: bad}])


@pytest.mark.parametrize("file", ["manifest.json", "daily.csv"])
def test_tampered_v3_inputs_fail(api, file):
    folder = _archive(api)
    path = folder / file
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="V3"):
        api._prior(folder.name)


@pytest.mark.parametrize(
    "override",
    [
        {"scope": {"as_of": "other"}},
        {"scope": {"execution_authorized": 0}},
        {"mode": "primary"},
        {"signal": "2014-05-05"},
    ],
)
def test_incompatible_rehashed_receipt_or_ledger_fails(api, override):
    with pytest.raises(ValueError, match="V3"):
        api._prior(_archive(api, **override).name)


def test_rejects_provenance_drift_and_inconsistent_participation(api, inputs):
    base = api.macro_inputs.evidence.return_value
    base.provenance["valuation"]["reviews"] = 120
    with pytest.raises(ValueError, match="historical V3 inputs"):
        api.evidence(*inputs)
    base.provenance["valuation"]["reviews"] = 119
    base.prior.breadth[DAYS[0]] = Participation(0.5, 2, 101, None)
    with pytest.raises(ValueError, match="turnover"):
        api.evidence(*inputs)


def test_outer_database_stamp_covers_margin_read(api, inputs):
    def replace_database(*args):
        replacement = inputs[0].with_suffix(".new")
        replacement.write_bytes(inputs[0].read_bytes())
        replacement.replace(inputs[0])
        return {}, {}

    api.load_margin.side_effect = replace_database
    with pytest.raises(ValueError, match="source changed"):
        api.evidence(*inputs)
